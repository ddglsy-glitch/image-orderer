'use strict';
// Kept separate so the existing organize, drag, and image-review flows stay intact.
const T33={prepPreview:null,prepTask:null,slotPreview:null};
const render32=render,renderResult32=renderResult,pollJob32=pollJob,setSession32=setSession;
render=function(){render32();$('prep-button').disabled=S.working;$('slot-button').disabled=S.working||!S.session;for(const e of $('prep-dialog').querySelectorAll('input,textarea,select,button:not([data-close])'))e.disabled=S.working;$('prep-execute').disabled=S.working||!T33.prepPreview;};
setSession=function(state){setSession32(state);if(state.color_hint_warnings?.length)notice('颜色记录有歧义，请指定颜色：'+state.color_hint_warnings.join('、'),true);};
renderResult=function(){
 const job=S.job;if(job?.operation!=='export-only')return renderResult32();
 const running=['queued','running'].includes(job.status),failed=job.status.endsWith('failed'),el=$('result');el.hidden=false;el.className='result'+(failed?' error':'');
 const message=running?'正在只读生成所选图片…':failed?'输出失败：'+job.error:job.status==='images-ready'?'ASIN 图片已生成':'ZIP 已生成';
 el.innerHTML=`<b>${esc(message)} · ${job.image_count} 张</b><p>颜色：${esc(job.colors.join('、'))}；位置：${esc(job.slots.join('、'))}。原图和排图未整理。</p>${running?'<div class="progress-bar"><i></i></div>':''}<p class="path">${esc(job.images_dir||job.zip_output||job.delivery_root)}</p><div class="actions">${(job.zip_files||[]).map((p,i)=>`<a href="/api/download/${job.task_id}/${i}">${esc(p.split(/[\\/]/).pop())} · 下载</a>`).join('')}${!running?'<button data-job-action="open">打开输出目录</button>':''}${job.images_dir&&!running?'<button data-job-action="images">打开 ASIN 图片</button><button data-job-action="pack">检查本批图片并生成 ZIP</button>':''}${job.status==='package-failed'?'<button data-job-action="retry">只重试输出</button>':''}</div>`;
};
async function pollSlotJob(id){
 S.working=true;render();let task;
 try{
  do{task=await api('/api/task/'+id);S.job=task;if(!['queued','running'].includes(task.status))break;renderResult();await new Promise(r=>setTimeout(r,350));}while(true);
  if(S.session?.session_id===task.session_id){
   if(['packaged','images-ready'].includes(task.status))S.session.last_output_job=task.task_id;
   await refreshRetryStatus(S.session);
  }else renderResult();
  await recent();if(task.status.endsWith('failed'))notice(task.error,true);
 }finally{S.working=false;render();}
}
pollJob=async function(id){const task=await api('/api/task/'+id);if(task.operation==='export-only')return pollSlotJob(id);return pollJob32(id);};

function invalidatePrep(){T33.prepEpoch=(T33.prepEpoch||0)+1;T33.prepPreview=null;$('prep-execute').disabled=true;}
function prepMode(){const merge=$('prep-mode').value==='merge';$('prep-merge-fields').hidden=!merge;$('prep-suffix-fields').hidden=merge;invalidatePrep();}
async function prepHistory(){const rows=await api('/api/prep-recent');$('prep-history').innerHTML=rows.map(t=>`<button data-prep-history="${t.task_id}">${esc(t.mode==='merge'?'合并':'后缀改名')} · ${esc(t.status)} · ${esc(t.destination)}</button>`).join('')||'<small>尚无准备记录。</small>';}
function renderPrepTask(){
 const t=T33.prepTask,el=$('prep-result');if(!t){el.hidden=true;return;}el.hidden=false;
 const running=['queued','running'].includes(t.status),failed=t.status.endsWith('failed');el.className='result'+(failed?' error':'');
 const message=running?`正在${t.mode==='merge'?'合并副本':'改名'} ${t.progress||0} / ${t.total}`:t.status==='merge-ready'?`合并完成，共 ${t.image_count} 张`:t.status==='renamed'?`改名完成，共 ${t.image_count} 张`:t.status==='undone'?'本批名称已撤销':'准备失败：'+(t.error||t.status);
 el.innerHTML=`<b>${esc(message)}</b>${running?'<div class="progress-bar"><i></i></div>':''}<p class="path">${esc(t.destination)}</p><div class="actions">${!running?'<button data-prep-action="open">打开目录</button>':''}${t.mode==='suffix'&&(t.status==='renamed'||t.recovery_status==='needs-recovery')?'<button data-prep-action="undo">'+(t.recovery_status==='needs-recovery'?'恢复中断改名':'撤销本批后缀改名')+'</button>':''}</div>`;
}
async function refreshPaths(){
 if(!S.session)return;const state=await api('/api/session/'+S.session.session_id);if(state.revision===S.session.revision)return;
 const history=S.history,checked=S.checked,byId=new Map(state.files.map(f=>[f.id,f]));
 setSession(state);S.history=history.map(h=>({...h,files:h.files.map(f=>{const current=byId.get(f.id);return current?{...f,source_path:current.source_path,file_id:current.file_id,sha256:current.sha256,size:current.size}:f;})}));S.checked=checked;render();
}
async function pollPreparation(id){
 S.working=true;render();let task;
 try{
  do{task=await api('/api/prep-task/'+id);T33.prepTask=task;renderPrepTask();if(!['queued','running'].includes(task.status))break;await new Promise(r=>setTimeout(r,350));}while(true);
  if(task.status==='merge-ready'&&$('prep-auto-open').checked){
   const state=await api('/api/session/'+task.session_id);await syncCatalog(state);setSession(state);S.job=null;renderResult();$('prep-dialog').close();notice('合并副本已打开，原文件夹保持原样。');
  }else if(task.mode==='suffix')await refreshPaths();
  await recent();await prepHistory();if(task.status.endsWith('failed'))notice(task.error,true);
 }finally{S.working=false;render();}
}
$('prep-button').onclick=guarded(async()=>{await flush();$('prep-mode').value='merge';$('prep-root').value=S.session?.root||'';$('prep-suffix').value='-';prepMode();renderPrepTask();await prepHistory();$('prep-dialog').showModal();});
$('prep-mode').onchange=prepMode;
for(const id of ['prep-sources','prep-output','prep-root','prep-suffix'])$(id).oninput=invalidatePrep;
async function pickPrep(kind,target,append=false){const result=await api('/api/select',{kind});if(!result.path)return;$(target).value=append?[$(target).value.trim(),result.path].filter(Boolean).join('\n'):result.path;invalidatePrep();}
$('prep-add-source').onclick=guarded(()=>pickPrep('images','prep-sources',true));
$('prep-choose-output').onclick=guarded(()=>pickPrep('output','prep-output'));
$('prep-choose-root').onclick=guarded(()=>pickPrep('images','prep-root'));
$('prep-preview').onclick=guarded(async()=>{
 await flush();invalidatePrep();const epoch=T33.prepEpoch,mode=$('prep-mode').value,body={mode,session_id:S.session?.session_id};
 if(mode==='merge'){body.sources=$('prep-sources').value.split(/\r?\n/).map(p=>p.trim()).filter(Boolean);body.output_root=$('prep-output').value;}else{body.root=$('prep-root').value;body.suffix=$('prep-suffix').value;}
 busy(true,'正在核对目录、名称和图片哈希…');try{
  const p=await api('/api/prep-preview',body);if(epoch!==T33.prepEpoch||!$('prep-dialog').open)return notice('准备条件已更改，请重新预览');T33.prepPreview=p;
  if (window.drawPreparationPreview34) window.drawPreparationPreview34(p); else {
  $('prep-summary').textContent=`${mode==='merge'?'复制合并':'原文件加后缀'}：${p.rows.length} 张图片；跳过 ${p.skipped_non_images} 个非图片文件。\n源目录：${p.sources.join('\n')}\n结果：${p.destination}\n${mode==='merge'?'同名自动避让，内容相同也全部保留。':'本次将修改文件名；颜色、槽位和图片字节保持。'}`;
  $('prep-rows').innerHTML=p.rows.map(r=>`<tr><td>${esc(r.source)}</td><td>${esc(r.destination)}</td></tr>`).join('');
  }$('prep-table').hidden=false;$('prep-execute').disabled=false;$('prep-execute').textContent=mode==='merge'?'确认合并副本':'确认加后缀';
 }finally{busy(false);}
});
$('prep-execute').onclick=guarded(async()=>{if(S.working||!T33.prepPreview)return;const id=T33.prepPreview.preview_id;invalidatePrep();const task=await api('/api/prep-run',{preview_id:id});await pollPreparation(task.task_id);});
$('prep-result').onclick=guarded(async e=>{const button=e.target.closest('[data-prep-action]');if(!button||!T33.prepTask)return;if(button.dataset.prepAction==='open')await api('/api/prep-open',{job_id:T33.prepTask.task_id});else{T33.prepTask=await api('/api/prep-undo',{job_id:T33.prepTask.task_id});await refreshPaths();renderPrepTask();await prepHistory();}});
$('prep-history').onclick=guarded(async e=>{const button=e.target.closest('[data-prep-history]');if(!button)return;invalidatePrep();T33.prepTask=await api('/api/prep-task/'+button.dataset.prepHistory);renderPrepTask();});

function slotButtons(){const chosen=[...$('export-slots').querySelectorAll('input:checked')];const valid=chosen.length&&($('export-color-mode').value==='all'||$('export-colors').querySelector('input:checked'));$('slot-images').disabled=!valid||S.working;$('slot-zip').disabled=!valid||S.working;T33.slotPreview=null;T33.slotEpoch=(T33.slotEpoch||0)+1;}
function showSlotSelection(order=null){
 const colors=actualColors(),selectedSlots=order?.slots||['MAIN'];
 $('export-slots').innerHTML=Array.from({length:9},(_,i)=>{const label=M.slot(i+1);return `<label><input type="checkbox" value="${label}" ${selectedSlots.includes(label)?'checked':''}> ${label}${i===0?'（主图）':''}</label>`;}).join('');
 $('export-color-mode').value=order?'colors':'all';$('export-colors-box').hidden=!order;
 $('export-colors').innerHTML=colors.map(c=>`<label><input type="checkbox" value="${esc(c)}" ${order?.colors.some(color=>M.sameColor(color,c))?'checked':''}> ${esc(c)}</label>`).join('');
 const unknown=S.files.filter(f=>!f.color).length;$('export-colors-note').textContent=`实际有图颜色 ${colors.length} 个；报告中的空颜色不加入。${unknown?'另有 '+unknown+' 张待指定颜色图片，不参与输出。':''}`;
 slotButtons();$('slot-dialog').showModal();
}
$('slot-button').onclick=guarded(async()=>{await flush();showSlotSelection();});
$('export-slots').onchange=slotButtons;$('export-colors').onchange=slotButtons;
$('export-color-mode').onchange=()=>{$('export-colors-box').hidden=$('export-color-mode').value==='all';slotButtons();};
for(const [id,value] of [['export-colors-all',true],['export-colors-none',false]])$(id).onclick=()=>{for(const box of $('export-colors').querySelectorAll('input'))box.checked=value;slotButtons();};
async function previewSlotOutput(action){
 await flush();if(!S.output_root&&!await chooseOutput())return;
 const epoch=T33.slotEpoch,slots=[...$('export-slots').querySelectorAll('input:checked')].map(e=>e.value),colors=$('export-color-mode').value==='all'?null:[...$('export-colors').querySelectorAll('input:checked')].map(e=>e.value);
 if(S.files.some(f=>(colors===null||colors.some(color=>M.sameColor(color,f.color)))&&f.position!==null&&slots.includes(M.slot(f.position))&&S.failed.has(f.id)))throw Error('本次选中的图片无法预览，请检查源文件或选择其他位置');
 busy(true,'正在核对所选位置和 ASIN…');try{
  const p=await api('/api/slot-preview',{session_id:S.session.session_id,action,colors,slots,output_root:S.output_root});if(epoch!==T33.slotEpoch||!$('slot-dialog').open)return notice('位置或颜色选择已更改，请重新预览');T33.slotPreview=p;
  if (window.drawSlotPreview34) window.drawSlotPreview34(p); else {
  $('slot-preview-summary').textContent=`只生成成品，原图不改名、不归档；主页面范围和整套排图不变。\n颜色：${p.colors.join('、')}\n位置：${p.slots.join('、')}\n预计 ${p.asin_count} 个 ASIN、${p.output_count} 张图片。\n缺位：${p.missing.length?p.missing.map(m=>m.color+' 缺 '+m.slots.join('、')).join('；'):'无'}${p.missing.length?'。确认后只输出已有图，不补位。':''}`;
  $('slot-preview-path').textContent='输出：'+p.delivery_root;$('slot-preview-rows').innerHTML=p.entries.map(e=>`<tr><td>${esc(e.source)}</td><td>${esc(e.color)} / ${e.slot}</td><td>${esc(e.target)}</td></tr>`).join('');
  }$('slot-execute').textContent=action==='images'?'确认生成 ASIN 图片':'确认生成 ZIP';$('slot-preview-dialog').showModal();
 }finally{busy(false);}
}
$('slot-images').onclick=guarded(()=>previewSlotOutput('images'));$('slot-zip').onclick=guarded(()=>previewSlotOutput('package'));
$('slot-execute').onclick=guarded(async()=>{if(S.working||!T33.slotPreview)return;const p=T33.slotPreview;S.working=true;render();try{const task=await api('/api/run',{preview_id:p.preview_id});T33.slotPreview=null;$('slot-preview-dialog').close();$('slot-dialog').close();await pollSlotJob(task.task_id);}finally{S.working=false;render();}});
$('slot-export-order').onclick=guarded(async()=>{
 if(!T33.slotPreview)throw Error('请重新预览');
 const response=await fetch('/api/slot-manifest',{method:'POST',headers:{'Content-Type':'application/json','X-Glassbox-Token':BOOT.token},body:JSON.stringify({preview_id:T33.slotPreview.preview_id})});
 if(!response.ok){const error=await response.json();throw Error(error.error||'导出失败');}
 const url=URL.createObjectURL(await response.blob()),a=document.createElement('a');a.href=url;a.download=S.session.root.split(/[\\/]/).pop()+'-按位置确认单-v5.json';a.click();setTimeout(()=>URL.revokeObjectURL(url),10000);notice('已导出第5版清单，旧工具会拒绝，避免误执行整套整理。');
});
const import32=$('import-file').onchange;
$('import-file').onchange=guarded(async e=>{
 const file=e.target.files[0];if(!file)return;
 busy(true,'正在读取清单…');
 try {
  const data=JSON.parse(await file.text());
  if(data.format_version!==5){await import32(e);return;}
  await scopeQueue.catch(()=>{});
  await flush();
  const plan=await api('/api/slot-from-order',{order:data});
  if(S.session?.session_id!==plan.session_id)await installSession(await api('/api/session/'+plan.session_id));
  showSlotSelection(plan);notice('已恢复按位置输出选择；主页面排图未更改。');
 }finally{e.target.value='';busy(false);}
});
render();
