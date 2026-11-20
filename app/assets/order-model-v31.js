(function(root,factory){if(typeof module==='object'&&module.exports)module.exports=factory();else root.LayoutModel=factory();})(typeof globalThis!=='undefined'?globalThis:this,function(){
  'use strict';
  const key=s=>String(s||'').normalize('NFKC').toLowerCase().replace(/[^\p{L}\p{N}]/gu,'');
  const clone=files=>files.map(f=>({...f}));
  function slot(n){if(!Number.isInteger(n)||n<1||n>9)throw Error('只有 MAIN 和 PT01–PT08 九个位置');return n===1?'MAIN':`PT${String(n-1).padStart(2,'0')}`;}
  function validate(files){
    const ids=new Set(),occupied=new Set();
    for(const f of files){
      if(ids.has(f.id))throw Error('同一图片重复出现');ids.add(f.id);
      if(f.position!==null){slot(f.position);if(!key(f.color)||!f.supported)throw Error('图片缺少颜色或无法放入槽位');
        const k=key(f.color)+':'+f.position;if(occupied.has(k))throw Error('同色位置已被占用');occupied.add(k);}
    }
    return files;
  }
  function drop(files,id,color,n,behavior='insert'){
    const result=clone(files),source=result.find(f=>f.id===id);
    if(!source)throw Error('图片不属于当前任务');
    if(!['insert','swap'].includes(behavior))throw Error('未知拖动方式');
    if(n!==null){slot(n);if(!color||!source.supported)throw Error('请先指定颜色，且图片必须能够预览');}
    const oldColor=source.color,oldPosition=source.position;
    if(key(oldColor)===key(color)&&oldPosition===n)return result;
    const occupant=n===null?null:result.find(f=>f.id!==id&&key(f.color)===key(color)&&f.position===n);
    if(occupant&&behavior==='swap'){
      occupant.color=oldPosition!==null?oldColor:color;occupant.position=oldPosition;
    }else if(occupant){
      if(key(oldColor)===key(color)&&oldPosition!==null){
        for(const f of result){
          if(f.id===id||key(f.color)!==key(color)||f.position===null)continue;
          if(oldPosition<n&&f.position>oldPosition&&f.position<=n)f.position--;
          else if(oldPosition>n&&f.position>=n&&f.position<oldPosition)f.position++;
        }
      }else{
        let carry=occupant;
        for(let target=n+1;carry&&target<=10;target++){
          const next=target<=9?result.find(f=>f.id!==id&&f.id!==carry.id&&key(f.color)===key(color)&&f.position===target):null;
          carry.position=target<=9?target:null;carry.color=color;carry=next;
        }
      }
    }
    source.color=color;source.position=n;return validate(result);
  }
  function toggle(files,id,color){
    if(!color)throw Error('请先选择颜色');const result=clone(files),source=result.find(f=>f.id===id);
    if(!source||!source.supported)throw Error('图片无法放入槽位');
    if(key(source.color)===key(color)&&source.position!==null){source.position=null;return validate(result);}
    source.position=null;const used=new Set(result.filter(f=>key(f.color)===key(color)&&f.position!==null).map(f=>f.position));
    const n=Array.from({length:9},(_,i)=>i+1).find(n=>!used.has(n));
    if(!n)throw Error(`${color} 的九个位置已满，请先腾空或用拖动插入`);
    source.color=color;source.position=n;return validate(result);
  }
  function batch(files,ids,n,color=null){
    slot(n);if(!ids.length)throw Error('请先勾选图片');const result=clone(files),chosen=result.filter(f=>ids.includes(f.id));
    if(chosen.length!==ids.length)throw Error('选中图片重复或不存在');
    for(const f of chosen){if(color)f.color=color;if(!key(f.color)||!f.supported)throw Error('选中图片缺少颜色或无法预览');f.position=n;}
    return validate(result);
  }
  function clear(files,color=undefined){const result=clone(files);for(const f of result)if(color===undefined||key(f.color)===key(color))f.position=null;return result;}
  return {key,slot,validate,drop,toggle,batch,clear,clone};
});
