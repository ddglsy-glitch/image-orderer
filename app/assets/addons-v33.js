'use strict';
// Kept separate so the existing organize, drag, and image-review flows stay intact.
const T33={prepPreview:null,prepTask:null,prepPending:null,prepError:null,slotPreview:null,slotEpoch:0,slotOwner:null,outputChoice:null};
const render32=render,renderResult32=renderResult,setSession32=setSession;
function affectsPreparationDraft(pending,state){
 return Boolean(state&&pending?.affectedSessions?.has(state.session_id));
}
function markPreparationSync(state=S.session){
 if(!state)return;
 if(affectsPreparationDraft(T33.prepPending,state))state.preparation_sync_pending=true;
 else delete state.preparation_sync_pending;
}
render=function(){
 render32();$('prep-button').disabled=S.batchWorking||Boolean(S.session?.save_conflict&&!T33.prepPending);$('slot-button').disabled=S.working||!S.session;
 $('slot-execute').disabled=S.working||!T33.slotPreview;
 for(const control of $('prep-dialog').querySelectorAll('input,textarea,select,button')){
  const canLeave=T33.prepError&&control.hasAttribute('data-close');
  control.disabled=S.batchWorking||Boolean(T33.prepPending&&!canLeave&&control.dataset.prepAction!=='resume');
 }
 $('prep-execute').disabled ||= !T33.prepPreview;
};
setSession=function(state){
 const previous=S.session;
 if(previous&&previous!==state&&($('slot-dialog').open||$('slot-preview-dialog').open)){
  if(previous.session_id!==state.session_id||previous.revision!==state.revision){
   if($('slot-preview-dialog').open)$('slot-preview-dialog').close();
   if($('slot-dialog').open)$('slot-dialog').close();
   resetSlotPreview();
  }else if(T33.slotOwner===previous)T33.slotOwner=state;
 }
 markPreparationSync(state);setSession32(state);
 if(state.color_hint_warnings?.length)notice('颜色记录有歧义，请指定颜色：'+state.color_hint_warnings.join('、'),true);
};
renderResult=function(){
 const job=S.job;if(job?.operation!=='export-only')return renderResult32();
 const running=['queued','running'].includes(job.status),failed=job.status.endsWith('failed'),el=$('result');el.hidden=false;el.className='result'+(failed?' error':'');
 const message=running?'正在只读生成所选图片…':failed?'输出失败：'+job.error:job.status==='images-ready'?'ASIN 图片已生成':'ZIP 已生成';
 const undo=batchUndoAction(job),retry=batchRetryAction(job);
 el.innerHTML=`<b>${esc(message)} · ${job.image_count} 张</b><p>颜色：${esc(job.colors.join('、'))}；位置：${esc(job.slots.join('、'))}。原图和排图未整理。</p>${running?'<div class="progress-bar"><i></i></div>':''}<p class="path">${esc(job.images_dir||job.zip_output||job.delivery_root)}</p><div class="actions">${(job.zip_files||[]).map((p,i)=>`<a href="${esc(zipDownloadUrl(job,i))}">${esc(p.split(/[\\/]/).pop())} · 下载${zipDownloadWarning(job,i)}</a>`).join('')}${!running?'<button data-job-action="open">打开输出目录</button>':''}${job.images_dir&&!running?'<button data-job-action="images">打开 ASIN 图片</button><button data-job-action="pack">检查本批图片并生成 ZIP</button>':''}${retry?`<button data-job-action="${retry.action}">${retry.label}</button>`:''}${undo?`<button data-job-action="${undo.action}">${undo.label}</button>`:''}</div>`;
};
function invalidatePrep(){T33.prepEpoch=(T33.prepEpoch||0)+1;T33.prepPreview=null;$('prep-execute').disabled=true;}
function prepMode(){const merge=$('prep-mode').value==='merge';$('prep-merge-fields').hidden=!merge;$('prep-suffix-fields').hidden=merge;invalidatePrep();}
let prepHistoryRequest = 0;
async function prepHistory(){
 const request=++prepHistoryRequest;
 const history=$('prep-history');
 try {
  const response=await api('/api/prep-recent?details=1');
  if(request!==prepHistoryRequest)return;
  const {tasks,warnings}=Array.isArray(response)?{tasks:response,warnings:[]}:response;
  const list=tasks.map(t=>`<button data-prep-history="${esc(t.task_id)}">${esc(t.mode==='merge'?'合并':'后缀改名')} · ${esc(t.status)} · ${esc(t.destination)}</button>`).join('')||'<small>没有可显示的准备记录。</small>';
  history.innerHTML=list+(warnings?.length?`<p class="muted"><small>${warnings.length} 个准备批次暂时无法读取。</small></p>`:'');
 } catch(error) {
  if(request===prepHistoryRequest)history.textContent='暂时无法读取最近准备批次：'+error.message;
 }
}
function preparationRunning(task){return ['queued','running'].includes(task.status);}
function renderPrepTask(){
 const t=T33.prepTask,pending=T33.prepPending,error=T33.prepError,el=$('prep-result');
 if(!t&&!pending){el.hidden=true;return;}el.hidden=false;
 const running=t&&preparationRunning(t),failed=t?.status.endsWith('failed');
 el.className='result'+(failed||error?' error':'');
 const message=error?'暂时无法核对准备批次':!t?'正在读取准备批次':running?`正在${t.mode==='merge'?'合并副本':'改名'} ${t.progress||0} / ${t.total}`:t.status==='merge-ready'?`合并完成，共 ${t.image_count} 张`:t.status==='renamed'?`改名完成，共 ${t.image_count} 张`:t.status==='undone'?'本批名称已撤销':'准备失败：'+(t.error||t.status);
 el.innerHTML=`<b>${esc(message)}</b>${running&&!error?'<div class="progress-bar"><i></i></div>':''}${error?`<p>${esc(pending.id)} · ${esc(error)}</p><p>可以关闭此窗口，再从「文件夹准备」继续核对本批。</p>`:''}<p class="path">${esc(t?.destination)}</p><div class="actions">${pending?(error?'<button data-prep-action="resume">继续核对本批</button>':''):'<button data-prep-action="open">打开目录</button>'}${!pending&&t?.mode==='suffix'&&(t.status==='renamed'||t.recovery_status==='needs-recovery')?'<button data-prep-action="undo">'+(t.recovery_status==='needs-recovery'?'恢复中断改名':'撤销本批后缀改名')+'</button>':''}</div>`;
 if(t?.status==='renamed'&&t.suffix_draft_warnings?.length){
  for(const warning of t.suffix_draft_warnings){const item=document.createElement('p');item.textContent=warning;el.append(item);}
 }
}
async function refreshPaths(owner){
 if(!owner||S.session!==owner)return;
 const state=await api('/api/session/'+owner.session_id);
 if(state.session_id!==owner.session_id)throw Error('返回的草稿与本批不符');
 if(S.session!==owner||state.revision===owner.revision)return;
 if(S.saved!==S.dirty)throw Error('当前草稿有未保存的修改，暂未同步文件名');
 const sameLayout=state.catalog_version===owner.catalog_version&&state.product===owner.product&&
  state.active_color===S.active&&(state.drag_behavior||'insert')===S.drag_behavior&&
  JSON.stringify(state.scope)===JSON.stringify(S.scope)&&JSON.stringify(state.extra_colors)===JSON.stringify(S.extra)&&
  state.files.length===S.files.length&&
  state.files.every((current,i)=>{
   const previous=S.files[i];
   return current.id===previous.id&&current.sha256===previous.sha256&&current.color===previous.color&&current.position===previous.position;
  });
 const history=S.history,checked=new Set(S.checked),failed=new Set(S.failed),byId=new Map(state.files.map(f=>[f.id,f]));
 if(state.catalog_version!==owner.catalog_version)await syncCatalog(state);
 if(S.session!==owner)return;
 setSession(state);
 if(sameLayout){
  S.history=history.map(h=>({...h,files:h.files.map(f=>{const current=byId.get(f.id);return current?{...f,source_path:current.source_path,file_id:current.file_id,sha256:current.sha256,size:current.size}:f;})}));
  S.checked=checked;S.failed=failed;render();
 }
}
async function managePreparation(operation,checkingPending=false){
 if(S.batchWorking||(S.working&&!checkingPending))return;
 S.working=true;render();
 try{await operation();}
 finally{S.working=false;render();}
}
async function followPreparation(pending){
 T33.prepPending=pending;T33.prepError=null;T33.prepTask=pending.task;
 markPreparationSync();
 renderPrepTask();render();
 let errors=0;
 for(;;){
  try{
   if(!pending.task||preparationRunning(pending.task)){
    const next=await api('/api/prep-task/'+pending.id);
    if(next.task_id!==pending.id)throw Error('准备批次状态与提交不一致');
    pending.task=next;T33.prepTask=next;T33.prepError=null;renderPrepTask();
    errors=0;
    if(preparationRunning(next)){await new Promise(resolve=>setTimeout(resolve,350));continue;}
   }
   const task=pending.task;
   if(task.status==='merge-ready'&&pending.autoOpen&&S.session===pending.owner){
    await installSession(await api('/api/session/'+task.session_id));
    $('prep-dialog').close();notice('合并副本已打开，原文件夹保持原样。');
   }else if(task.mode==='suffix'){
    const active=S.session;
    const affected=task.affected_session_ids?task.affected_session_ids.includes(active?.session_id):
     pending.affectedSessions?affectsPreparationDraft(pending,active):active===pending.owner;
    if(affected)await refreshPaths(active);
   }
   if(task.status.endsWith('failed'))notice(task.error||'准备失败',true);
   break;
  }catch(error){
   if(++errors===3){
    if(pending.submitted)T33.prepError=error.message;
    else {
     T33.prepTask=T33.prepPending=null;markPreparationSync();
     notice('暂时无法读取准备批次 '+pending.id+'：'+error.message,true);
     void prepHistory();
    }
    renderPrepTask();
    return;
   }
   await new Promise(resolve=>setTimeout(resolve,350));
  }
 }
 T33.prepPending=null;T33.prepError=null;markPreparationSync();renderPrepTask();
 void recent(true);
 void prepHistory();
}
function showPendingPreparation(){
 if(!T33.prepPending)return false;
 T33.prepTask=T33.prepPending.task;renderPrepTask();render();$('prep-dialog').showModal();return true;
}
$('prep-dialog').addEventListener('cancel',event=>{if(S.batchWorking||(T33.prepPending&&!T33.prepError))event.preventDefault();});
$('prep-button').onclick=guarded(async()=>{if(showPendingPreparation())return;await flush();$('prep-mode').value='merge';$('prep-root').value=S.session?.root||'';$('prep-suffix').value='-';prepMode();renderPrepTask();$('prep-dialog').showModal();await prepHistory();});
$('prep-mode').onchange=prepMode;
for(const id of ['prep-sources','prep-output','prep-root','prep-suffix'])$(id).oninput=invalidatePrep;
async function pickPrep(kind,target,append=false){const result=await api('/api/select',{kind});if(!result.path)return;$(target).value=append?[$(target).value.trim(),result.path].filter(Boolean).join('\n'):result.path;invalidatePrep();}
$('prep-add-source').onclick=guarded(()=>pickPrep('images','prep-sources',true));
$('prep-choose-output').onclick=guarded(()=>pickPrep('output','prep-output'));
$('prep-choose-root').onclick=guarded(()=>pickPrep('images','prep-root'));
$('prep-preview').onclick=guarded(async()=>{
 if(T33.prepPending)return;
 await flush();invalidatePrep();const epoch=T33.prepEpoch,mode=$('prep-mode').value,body={mode,session_id:S.session?.session_id};
 if(mode==='merge'){body.sources=$('prep-sources').value.split(/\r?\n/).map(p=>p.trim()).filter(Boolean);body.output_root=$('prep-output').value;}else{body.root=$('prep-root').value;body.suffix=$('prep-suffix').value;}
 busy(true,'正在核对目录、名称和图片哈希…');try{
  const p=await api('/api/prep-preview',body);if(epoch!==T33.prepEpoch||!$('prep-dialog').open)return notice('准备条件已更改，请重新预览');T33.prepPreview=p;
  if (window.drawPreparationPreview34) window.drawPreparationPreview34(p); else {
  $('prep-summary').textContent=`${mode==='merge'?'复制合并':'原文件加后缀'}：${p.rows.length} 张图片；跳过 ${p.skipped_non_images} 个非图片文件。\n源目录：${p.sources.join('\n')}\n结果：${p.destination}\n${mode==='merge'?'同名自动避让，内容相同也全部保留。':'本次将修改文件名；颜色、槽位和图片字节保持。'}`;
  if (p.merge_product_warning || p.catalog_warning) $('prep-summary').textContent += '\n' + (p.merge_product_warning || p.catalog_warning);
  $('prep-rows').innerHTML=p.rows.map(r=>`<tr><td>${esc(r.source)}</td><td>${esc(r.destination)}</td></tr>`).join('');
  }
  if(p.suffix_draft_warnings?.length)$('prep-summary').textContent+='\n'+p.suffix_draft_warnings.join('\n');
  $('prep-table').hidden=false;$('prep-execute').disabled=false;$('prep-execute').textContent=mode==='merge'?'确认合并副本':'确认加后缀';
 }finally{busy(false);}
});
$('prep-execute').onclick=guarded(async()=>{
 const preview=T33.prepPreview;
 if(!preview||T33.prepPending)return;
 await scopeQueue.catch(()=>{});
 if(preview!==T33.prepPreview||!$('prep-dialog').open)return;
 return managePreparation(async()=>{
  const owner=S.session,autoOpen=$('prep-auto-open').checked;
  await flush();
  const task=await api('/api/prep-run',{preview_id:preview.preview_id});
  invalidatePrep();
  const affectedSessions=new Set(preview.mode==='suffix'?Object.keys(preview.session_revisions):[]);
  await followPreparation({id:task.task_id,task,owner,autoOpen,affectedSessions,submitted:true});
 });
});
$('prep-result').onclick=guarded(async e=>{
 const action=e.target.closest('[data-prep-action]')?.dataset.prepAction;
 if(!action)return;
 const selected=T33.prepTask;
 if(action==='undo'){
  await scopeQueue.catch(()=>{});
  if(selected!==T33.prepTask||!$('prep-dialog').open)return;
 }
 return managePreparation(async()=>{
  if(action==='resume'&&T33.prepPending)return followPreparation(T33.prepPending);
  const current=T33.prepTask;
  if(!current||T33.prepPending)return;
  if(action==='open')await api('/api/prep-open',{job_id:current.task_id});
  if(action==='undo'){
   const owner=S.session;
   await flush();
   const task=await api('/api/prep-undo',{job_id:current.task_id});
   const ids=task.affected_session_ids??(owner?[owner.session_id]:[]);
   const affectedSessions=new Set(ids);
   await followPreparation({id:task.task_id,task,owner,affectedSessions,submitted:true});
  }
 },action==='resume');
});
$('prep-history').onclick=guarded(e=>{
 const id=e.target.closest('[data-prep-history]')?.dataset.prepHistory;
 if(!id||T33.prepPending)return;
 return managePreparation(()=>{invalidatePrep();return followPreparation({id,task:null,owner:S.session});});
});

function resetSlotPreview(){
 T33.slotEpoch++;T33.slotPreview=null;T33.slotOwner=null;
 $('slot-images').textContent='生成 ASIN 图片';$('slot-zip').textContent='生成 ZIP';
}
function visibleSlotPreview(plan){
 return Boolean(plan&&T33.slotPreview===plan&&S.session===T33.slotOwner&&$('slot-preview-dialog').open);
}
function slotButtons(){
 const chosen=[...$('export-slots').querySelectorAll('input:checked')];
 const valid=chosen.length&&($('export-color-mode').value==='all'||$('export-colors').querySelector('input:checked'));
 $('slot-images').disabled=!valid||S.working;
 $('slot-zip').disabled=!valid||S.working;
 resetSlotPreview();
 window.drawSlotScope34?.();
}
function showSlotSelection(){
 const colors=actualColors(), scoped=S.scope?.mode==='colors';
 $('export-slots').innerHTML=Array.from({length:9},(_,i)=>{
  const label=M.slot(i+1), name=i===0?'主图':`第${i}张附图`;
  return `<label><input type="checkbox" value="${label}" ${i===0?'checked':''}> ${label}（${name}）</label>`;
 }).join('');
 $('export-color-mode').value=scoped?'colors':'all';
 $('export-colors-box').hidden=!scoped;
 $('export-colors').innerHTML=colors.map(c=>{
  const checked=scoped&&M.allows(S.scope,c)?' checked':'';
  return `<label><input type="checkbox" value="${esc(c)}"${checked}> ${esc(c)}</label>`;
 }).join('');
 const unknown=S.files.filter(f=>!f.color).length;$('export-colors-note').textContent=`实际有图颜色 ${colors.length} 个；报告中的空颜色不加入。${unknown?'另有 '+unknown+' 张待指定颜色图片，不参与输出。':''}`;
 slotButtons();$('slot-dialog').showModal();
}
$('slot-button').onclick=guarded(async()=>{
 const owner=S.session;
 if(!owner||S.working||$('slot-dialog').open)return;
 await flush();
 if(S.session===owner&&!S.working&&!$('slot-dialog').open)showSlotSelection();
});
$('slot-dialog').addEventListener('close',()=>{if(!$('slot-dialog').open)resetSlotPreview();});
$('export-slots').onchange=slotButtons;$('export-colors').onchange=slotButtons;
$('export-color-mode').onchange=()=>{$('export-colors-box').hidden=$('export-color-mode').value==='all';slotButtons();};
for(const [id,value] of [['export-colors-all',true],['export-colors-none',false]])$(id).onclick=()=>{for(const box of $('export-colors').querySelectorAll('input'))box.checked=value;slotButtons();};
function showSlotPreview(p){
 if (window.drawSlotPreview34) window.drawSlotPreview34(p); else {
  $('slot-preview-summary').textContent=`只生成成品，原图不改名、不归档；主页面范围和整套排图不变。\n颜色：${p.colors.join('、')}\n位置：${p.slots.join('、')}\n预计 ${p.asin_count} 个 ASIN、${p.output_count} 张图片。\n缺位：${p.missing.length?p.missing.map(m=>m.color+' 缺 '+m.slots.join('、')).join('；'):'无'}${p.missing.length?'。确认后只输出已有图，不补位。':''}`;
  $('slot-preview-path').textContent='输出：'+p.delivery_root;$('slot-preview-rows').innerHTML=p.entries.map(e=>`<tr><td>${esc(e.source)}</td><td>${esc(e.color)} / ${e.slot}</td><td>${esc(e.target)}</td></tr>`).join('');
 }
 $('slot-execute').textContent=p.action==='images'?'确认生成 ASIN 图片':'确认生成 ZIP';
 $('slot-execute').disabled=S.working;
 const dialog=$('slot-preview-dialog'), back=dialog.querySelector('[data-close]');
 if(back)back.textContent=$('slot-dialog').open?'返回选择':'关闭';
 dialog.showModal();T33.slotPreview=p;T33.slotOwner=S.session;
}
async function previewSlotOutput(action){
 const session=S.session,dialog=$('slot-dialog');
 if(!session||S.working||!dialog.open||$('slot-preview-dialog').open)return;
 resetSlotPreview();
 const epoch=T33.slotEpoch;
 const current=()=>S.session===session&&T33.slotEpoch===epoch&&dialog.open;
 const slots=[...$('export-slots').querySelectorAll('input:checked')].map(e=>e.value);
 const colors=$('export-color-mode').value==='all'?null:[...$('export-colors').querySelectorAll('input:checked')].map(e=>e.value);
 const button=$(action==='images'?'slot-images':'slot-zip'),caption=button.textContent;
 button.textContent=action==='images'?'正在预览 ASIN 图片…':'正在预览 ZIP…';
 try{
  requireOutputProduct(action);
  await flush();
  if(!current())return;
  const revision=session.revision;
  const checkRevision=()=>{if(session.revision!==revision)throw Error(DRAFT_REVISION_CONFLICT);};
  if(S.files.some(f=>(colors===null||colors.some(color=>M.sameColor(color,f.color)))&&f.position!==null&&slots.includes(M.slot(f.position))&&S.failed.has(f.id)))throw Error('本次选中的图片无法预览，请检查源文件或选择其他位置');
  const {output_root}=await api('/api/settings');
  if(!current())return;
  checkRevision();
  if(S.output_root!==output_root){S.output_root=output_root;render();}
  if(!output_root){
   T33.outputChoice??=chooseOutput().finally(()=>{T33.outputChoice=null;});
   if(!await T33.outputChoice||!current())return;
   checkRevision();
  }
  requireOutputProduct(action);
  const body={session_id:session.session_id,revision,action,colors,slots};
  if(window.reviewSkuOutput){
   body.review_id=await window.reviewSkuOutput(body);
   if(!current()||body.review_id===false)return;
   checkRevision();
   requireOutputProduct(action);
  }
  const plan=await api('/api/slot-preview',body);
  if(!current())return;
  checkRevision();
  if(plan.session_id!==session.session_id||plan.action!==action)throw Error('返回的预览与所选操作不符，请重新预览。');
  showSlotPreview(plan);
 }catch(error){if(current())throw error;}
 finally{if(T33.slotEpoch===epoch)button.textContent=caption;}
}
$('slot-preview-dialog').addEventListener('close',()=>{
 // The native close event is queued. A new selection or a new request may
 // already have retired that preview and started a different epoch.
 if(!$('slot-preview-dialog').open && T33.slotPreview)resetSlotPreview();
});
$('slot-images').onclick=guarded(()=>previewSlotOutput('images'));$('slot-zip').onclick=guarded(()=>previewSlotOutput('package'));
$('slot-execute').onclick=guarded(async()=>{
 const p=T33.slotPreview;
 if(S.working||!visibleSlotPreview(p))return;
 return submitBatch(() => {
  requireOutputProduct(p.action);
  return api('/api/run',{preview_id:p.preview_id});
 }, () => {
  T33.slotPreview=null;
  $('slot-preview-dialog').close();
  if($('slot-dialog').open)$('slot-dialog').close();
 }, () => visibleSlotPreview(p), $('slot-preview-dialog'));
});
$('slot-export-order').onclick=guarded(async()=>{
 const plan=T33.slotPreview;
 if(!visibleSlotPreview(plan))throw Error('请重新预览');
 requireOutputProduct(plan.action);
 const response=await fetch('/api/slot-manifest',{method:'POST',headers:{'Content-Type':'application/json','X-Glassbox-Token':BOOT.token},body:JSON.stringify({preview_id:plan.preview_id})});
 await saveOrderDownload(response, '图序-按位置确认单-v5.json');
 notice('已导出第5版清单，旧工具会拒绝，避免误执行整套整理。');
});
const import32=$('import-file').onchange;
$('import-file').onchange=guarded(async e=>{
 const file=e.target.files[0];if(!file)return;
 const session=S.session;
 busy(true,'正在读取清单…');
 try {
  const order=(await file.text()).trim();
  const data=JSON.parse(order);
  if(data.format_version!==5){await import32(e,order,session);return;}
  const checkOwner=()=>{if(S.session!==session)throw Error(DRAFT_REVISION_CONFLICT);};
  await scopeQueue.catch(()=>{});
  checkOwner();await flush();checkOwner();
  const plan=await apiJson('/api/slot-from-order','{"order":'+order+'}');
  checkOwner();
  if(session?.session_id!==plan.session_id){
   const state=await api('/api/session/'+plan.session_id);
   checkOwner();
   if(state.session_id!==plan.session_id||!await installSession(state,session))throw Error(DRAFT_REVISION_CONFLICT);
  }
  if(S.session?.session_id!==plan.session_id)throw Error(DRAFT_REVISION_CONFLICT);
  resetSlotPreview();showSlotPreview(plan);
 }finally{e.target.value='';busy(false);}
});
render();
