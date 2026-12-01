(function(root,factory){if(typeof module==='object'&&module.exports)module.exports=factory();else root.LayoutModel=factory();})(typeof globalThis!=='undefined'?globalThis:this,function(){
  'use strict';
  const colorKeys=new Map();
  function registerColorKeys(rows=[]){
    for(const [label,spelling,collision] of rows)colorKeys.set(label,{spelling,collision});
  }
  const knowsColor=label=>colorKeys.has(label);
  // Older loopback servers still use the original browser fallback. Current
  // servers provide both keys before any color is available for editing.
  const key=s=>colorKeys.get(s)?.collision??String(s||'').normalize('NFKC').toLowerCase().replace(/[^\p{L}\p{N}]/gu,'');
  const aliasKey=s=>colorKeys.get(s)?.spelling??String(s||'').normalize('NFKC').toLowerCase().replace(/[\p{White_Space}\u001c-\u001f]/gu,'');
  const sameColor=(a,b)=>aliasKey(a)===aliasKey(b);
  const clone=files=>files.map(f=>({...f}));
  function slot(n){if(!Number.isInteger(n)||n<1||n>9)throw Error('只有 MAIN 和 PT01–PT08 九个位置');return n===1?'MAIN':`PT${String(n-1).padStart(2,'0')}`;}
  function slotKey(color,position){return aliasKey(color)+':'+position;}
  function occupiedSlots(files){
    const occupied=new Map();
    for(const row of files){
      if(row.position===null)continue;
      const key=slotKey(row.color,row.position);
      if(!occupied.has(key))occupied.set(key,new Set());
      occupied.get(key).add(row.id);
    }
    return occupied;
  }
  function validate(files, previous=null){
    const ids=new Set();
    for(const f of files){
      if(ids.has(f.id))throw Error('同一图片重复出现');ids.add(f.id);
      if(f.position!==null){slot(f.position);if(!key(f.color)||!f.supported)throw Error('图片缺少颜色或无法放入槽位');}
    }
    const remaining=[...occupiedSlots(files)].filter(([,members])=>members.size>1);
    if(!remaining.length)return files;
    if(!previous)throw Error('同色位置已被占用');
    const baseline=occupiedSlots(previous);
    const count=[...baseline.values()].reduce((total,members)=>total+(members.size>1?members.size:0),0);
    if(remaining.some(([key,members])=>[...members].some(id=>!baseline.get(key)?.has(id))) ||
        remaining.reduce((total,[,members])=>total+members.size,0)>=count)
      throw Error('同色位置已被占用。请在全量排图中逐步减少原有冲突。');
    return files;
  }
  function validateEdit(before,after,scope,repair){
    return checkScope(before,validate(after,repair&&(!scope||scope.mode==='all')?before:null),scope);
  }
  function drop(files,id,color,n,behavior='insert',scope=null,repair=false){
    const result=clone(files),source=result.find(f=>f.id===id);
    if(!source)throw Error('图片不属于当前任务');
    if(!['insert','swap'].includes(behavior))throw Error('未知拖动方式');
    if(n!==null){slot(n);if(!color||!source.supported)throw Error('请先指定颜色，且图片必须能够预览');}
    const oldColor=source.color,oldPosition=source.position;
    if(sameColor(oldColor,color)&&oldPosition===n)return files;
    const occupant=n===null?null:result.find(f=>f.id!==id&&sameColor(f.color,color)&&f.position===n);
    if(occupant&&behavior==='swap'){
      occupant.color=oldPosition!==null?oldColor:color;occupant.position=oldPosition;
    }else if(occupant){
      if(sameColor(oldColor,color)&&oldPosition!==null){
        for(const f of result){
          if(f.id===id||!sameColor(f.color,color)||f.position===null)continue;
          if(oldPosition<n&&f.position>oldPosition&&f.position<=n)f.position--;
          else if(oldPosition>n&&f.position>=n&&f.position<oldPosition)f.position++;
        }
      }else{
        let carry=occupant;
        for(let target=n+1;carry&&target<=10;target++){
          const next=target<=9?result.find(f=>f.id!==id&&f.id!==carry.id&&sameColor(f.color,color)&&f.position===target):null;
          carry.position=target<=9?target:null;carry.color=color;carry=next;
        }
      }
    }
    source.color=color;source.position=n;return validateEdit(files,result,scope,repair);
  }
  function appendTarget(files,id,color,scope=null,canPreview=true){
    const source=files.find(f=>f.id===id);
    if(!source)throw Error('图片不属于当前任务');
    if(!key(color))throw Error('请指定目标颜色');
    if(!allows(scope,source.color)||!allows(scope,color))throw Error('未选颜色只读；请先将来源和目标颜色都加入本次范围');
    if(sameColor(source.color,color))return {color:source.color,position:source.position,unchanged:true};
    const last=Math.max(0,...files.filter(f=>sameColor(f.color,color)&&f.position!==null).map(f=>f.position));
    return {color,position:source.supported&&canPreview&&last<9?last+1:null,unchanged:false};
  }
  function appendToColor(files,id,color,scope=null,canPreview=true,repair=false){
    const target=appendTarget(files,id,color,scope,canPreview),result=clone(files);
    if(target.unchanged)return result;
    const index=result.findIndex(f=>f.id===id),source=result[index];
    source.color=target.color;source.position=target.position;
    if(target.position===null){result.splice(index,1);result.push(source);}
    return validateEdit(files,result,scope,repair);
  }
  function toggle(files,id,color,scope=null,repair=false){
    if(!color)throw Error('请先选择颜色');const result=clone(files),source=result.find(f=>f.id===id);
    if(!source||!source.supported)throw Error('图片无法放入槽位');
    if(sameColor(source.color,color)&&source.position!==null){source.position=null;return validateEdit(files,result,scope,repair);}
    source.position=null;const used=new Set(result.filter(f=>sameColor(f.color,color)&&f.position!==null).map(f=>f.position));
    const n=Array.from({length:9},(_,i)=>i+1).find(n=>!used.has(n));
    if(!n)throw Error(`${color} 的九个位置已满，请先腾空或用拖动插入`);
    source.color=color;source.position=n;return validateEdit(files,result,scope,repair);
  }
  function batch(files,ids,n,color=null,scope=null,repair=false){
    slot(n);if(!ids.length)throw Error('请先勾选图片');const result=clone(files),chosen=result.filter(f=>ids.includes(f.id));
    if(chosen.length!==ids.length)throw Error('选中图片重复或不存在');
    for(const f of chosen){if(color)f.color=color;if(!key(f.color)||!f.supported)throw Error('选中图片缺少颜色或无法预览');f.position=n;}
    return validateEdit(files,result,scope,repair);
  }
  function clear(files,color=undefined,scope=null,repair=false){
    const result=clone(files);
    for(const f of result)if(allows(scope,f.color)&&(color===undefined||sameColor(f.color,color)))f.position=null;
    return repair?validateEdit(files,result,scope,repair):checkScope(files,result,scope);
  }
  function allows(scope,color){return !scope||scope.mode==='all'||!!color&&scope.colors.some(c=>sameColor(c,color));}
  function checkScope(before,after,scope){
    if(!scope||scope.mode==='all')return after;
    const original=new Map(before.map(f=>[f.id,f]));
    for(const row of after){const old=original.get(row.id);if(old&&(old.color!==row.color||old.position!==row.position)&&(!allows(scope,old.color)||!allows(scope,row.color)))throw Error('未选颜色只读；请先将来源和目标颜色都加入本次范围');}
    return after;
  }
  return {registerColorKeys,knowsColor,key,aliasKey,sameColor,slot,validate,validateEdit,drop,appendTarget,appendToColor,toggle,batch,clear,clone,allows,checkScope};
});
