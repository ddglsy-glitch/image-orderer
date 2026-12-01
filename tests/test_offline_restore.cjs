const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {webcrypto} = require('node:crypto');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

function offlinePage(version,catalog=null) {
  const name = version === 1 ? 'image-orderer.html' : 'image-orderer-v2.html';
  const html = readFileSync(path.join(__dirname,'../app/assets',name),'utf8');
  const source = html.split('<script id="order-app">')[1].split('</script>')[0];
  const elements=new Map(),downloads=[];
  const $ = id => {
    if(id==='catalog-data')return catalog?{textContent:JSON.stringify(catalog)}:null;
    if(!elements.has(id))elements.set(id,{value:'',addEventListener(name,fn){this['on'+name]=fn;},showModal(){this.open=true;},close(){this.open=false;}});
    return elements.get(id);
  };
  let blob;
  const view=vm.createContext({
    document:{getElementById:$,querySelectorAll:()=>[],addEventListener(){},body:{append(){}},
      createElement(){return {click(){downloads.push(blob);},remove(){}};}},
    window:{addEventListener(){}},confirm:()=>true,structuredClone,crypto:webcrypto,Blob,setTimeout(){},clearTimeout(){},
    URL:{createObjectURL(value){blob=value;return 'blob:local';},revokeObjectURL(){}},
    Image:class{set src(value){if(value)queueMicrotask(()=>this.onload());}},
  });
  vm.runInContext(source,view);
  return {$,view,downloads,state:vm.runInContext('state',view)};
}

function entry(name, sample=1) {
  return {name,webkitRelativePath:'ME123/'+name,size:1,lastModified:1,arrayBuffer:async()=>Uint8Array.of(sample).buffer};
}

const originals=['Red-1.jpg','Red-2.png'];
const v2Only=['source.PSD','original.JFIF','icon.ICO','camera.RAW','digital.DNG'];
const files=()=>[...originals,...v2Only].map(name=>entry(name));
async function legacyExport() {
  const v1=offlinePage(1);
  await v1.view.loadFolder(files());
  assert.deepEqual([...v1.state.files.keys()],originals);
  v1.view.toggle(originals[1]);
  v1.view.toggle(originals[0]);
  v1.view.command('confirm');
  await v1.$('export-button').onclick();
  assert.equal(v1.downloads.length,1);
  return JSON.parse(await v1.downloads[0].text());
}

function restore(page,order) {
  return page.$('import-input').onchange({target:{files:[{text:async()=>JSON.stringify(order)}]}});
}

test('v2 restores an original v1 download and lists v2-only files as untouched in its own export', async () => {
  const order=await legacyExport();
  const v2=offlinePage(2);
  await v2.view.loadFolder(files());
  const selected=v2.state.files;
  await restore(v2,order);
  assert.equal(v2.state.files,selected);
  assert.deepEqual([...v2.state.marks].map(([name,mark])=>[name,mark.position]),[[originals[1],1],[originals[0],2]]);
  v2.$('preview-button').onclick();
  assert.equal(v2.$('preview-dialog').open,true);
  await v2.$('confirmed-export').onclick();
  const restored=JSON.parse(await v2.downloads[0].text());
  assert.equal(restored.format_version,2);
  assert.equal(restored.unmarked_policy,'keep');
  assert.deepEqual(restored.untouched.sort(),[...v2Only].sort());
  assert.deepEqual(restored.renames.map(row=>row.source),[originals[1],originals[0]]);
  assert.deepEqual(restored.files.map(row=>row.path).sort(),[...originals,...v2Only].sort());

  const own=offlinePage(2);
  await own.view.loadFolder(files());
  await restore(own,restored);
  assert.deepEqual([...own.state.marks].map(([name,mark])=>[name,mark.position]),[[originals[1],1],[originals[0],2]]);
  await own.view.loadFolder(files().filter(file=>file.name!==v2Only[0]));
  await restore(own,restored);
  assert.match(own.$('notice').textContent,/导入失败.*图片数量变化/);
});

test('v1 restore rejects a missing, changed or substituted member without changing current marks', async () => {
  const order=await legacyExport();
  for(const replacement of [null,entry('Red-3.png'),entry(originals[1],2)]) {
    const v2=offlinePage(2);
    const present=files().filter(file=>file.name!==originals[1]);
    if(replacement)present.push(replacement);
    await v2.view.loadFolder(present);
    v2.view.addColor('Blue');
    v2.view.toggle(originals[0]);
    const prior=v2.state.marks;
    await restore(v2,order);
    assert.equal(v2.state.marks,prior);
    assert.match(v2.$('notice').textContent,replacement?/导入失败.*Red-2\.png/:/导入失败.*图片数量变化/);
  }
  const v2=offlinePage(2);
  await v2.view.loadFolder(files());
  const extra=v2Only[0];
  const substituted={...order,files:[order.files[0],{...order.files[1],path:extra}]};
  await restore(v2,substituted);
  assert.match(v2.$('notice').textContent,/导入失败.*source\.PSD/);
  assert.equal(v2.state.marks.size,0);
});

test('v2 keeps sequential and fixed editing behavior across its own draft restore',async()=>{
  const names=['Red-1.jpg','Red-2.jpg','Red-3.jpg'];
  const inputs=names.map(name=>entry(name));
  const marks=page=>[...page.state.marks].map(([name,mark])=>[name,mark.position,mark.method]);
  for(const fixed of [false,true]){
    const original=offlinePage(2),restored=offlinePage(2);
    await original.view.loadFolder(inputs);
    original.view.addColor('Red');
    for(const name of names)original.view.toggle(name);
    if(fixed){
      original.state.checked.add(names[2]);
      original.$('batch-color').value='active';
      original.$('fixed-slot').value='PT08';
      original.$('apply-fixed').onclick();
    }
    await original.$('draft-button').onclick();
    const order=JSON.parse(await original.downloads[0].text());
    await restored.view.loadFolder(inputs);
    await restore(restored,order);
    assert.deepEqual(marks(restored),marks(original));
    for(const page of [original,restored])page.view.toggle(names[0]);
    const expected=fixed?[[names[1],2,'sequence'],[names[2],9,'fixed']]
                        :[[names[1],1,'sequence'],[names[2],2,'sequence']];
    assert.deepEqual(marks(original),expected);
    assert.deepEqual(marks(restored),expected);

    delete order.ui.marks;
    await restore(restored,order);
    assert.ok([...restored.state.marks.values()].every(mark=>mark.method==='fixed'));
    assert.equal(restored.state.marks.size,3);
    order.ui.marks=[[names[0],{method:'sequence',color:'Blue',position:1}],
                    [names[1],{method:'sequence',color:'Red',position:3}]];
    await restore(restored,order);
    assert.equal(restored.state.marks.get(names[0]).method,'fixed');
    assert.equal(restored.state.marks.get(names[1]).method,'fixed');
  }
});

test('offline pages use the Python image suffix for new manifests and verify the entire old inventory',async()=>{
  const names=['Red-1.jpg','.PNG','jpg','.hidden.PNG','..jpg','clip.psd'];
  const inputs=names.map(n=>entry(n));
  for(const version of [1,2]){
    const page=offlinePage(version);
    await page.view.loadFolder(inputs);
    const ordinary=version===1?['Red-1.jpg','.hidden.PNG','..jpg']:['Red-1.jpg','.hidden.PNG','..jpg','clip.psd'];
    assert.deepEqual([...page.state.files.keys()].sort(),ordinary.sort());
    if(version===2)page.view.addColor('Red');
    page.view.toggle('Red-1.jpg');
    await page.$('draft-button').onclick();
    const current=JSON.parse(await page.downloads[0].text());
    assert.equal(current.inventory_policy,'photo-suffix');
    assert.deepEqual(current.files.map(f=>f.path).sort(),ordinary);
    const hash=current.files[0].sha256,old=structuredClone(current);
    delete old.inventory_policy;
    for(const path of ['jpg','.PNG']){
      old.files.push({path,size:1,sha256:hash,source_number:null});
      if(version===1){old.unassigned.push(path);old.membership[path]=null;}
      else old.untouched.push(path);
    }
    for(const reader of version===1?[1,2]:[2]){
      const opened=offlinePage(reader);
      await opened.view.loadFolder(inputs);await restore(opened,old);
      assert.match(opened.$('notice').textContent,/原文件校验通过/);
      assert.equal(opened.state.files.has('jpg'),false);
      assert.equal(opened.state.files.has('.PNG'),false);
      await opened.$('draft-button').onclick();
      const rewritten=JSON.parse(await opened.downloads.at(-1).text());
      assert.equal(rewritten.inventory_policy,'photo-suffix');
      assert.ok(rewritten.files.every(f=>!['jpg','.PNG'].includes(f.path)));
      for(const changed of ['jpg','.PNG']){
        await opened.view.loadFolder(names.map(n=>entry(n,n===changed?2:1)));await restore(opened,old);
        assert.ok(opened.$('notice').textContent.includes('内容变化：'+changed));
      }
      await opened.view.loadFolder(inputs.filter(f=>f.name!=='jpg'));await restore(opened,old);
      assert.match(opened.$('notice').textContent,/数量变化/);
      await opened.view.loadFolder(inputs);await restore(opened,{...old,inventory_policy:'photo-suffix'});
      assert.match(opened.$('notice').textContent,/数量变化/);
    }
    const marked=structuredClone(old),reader=offlinePage(version);
    marked.groups[0].order.push('jpg');
    if(version===1){marked.unassigned=marked.unassigned.filter(p=>p!=='jpg');marked.membership.jpg=marked.groups[0].id;}
    else {marked.untouched=marked.untouched.filter(p=>p!=='jpg');marked.groups[0].slots.jpg='PT01';}
    await reader.view.loadFolder(inputs);await restore(reader,marked);
    assert.match(reader.$('notice').textContent,/原文件校验通过/);
    assert.ok(reader.state.files.has('jpg'));
    await reader.$('draft-button').onclick();
    assert.match(reader.$('notice').textContent,/没有图片扩展名.*jpg/);
    if(version===1)reader.view.exclude('jpg');else reader.view.toggle('jpg');
    await reader.$('draft-button').onclick();
    assert.ok(JSON.parse(await reader.downloads.at(-1).text()).files.every(f=>f.path!=='jpg'));
  }
});

test('punctuation stays part of a color when grouping files or applying a fixed position',async()=>{
  const names=['Blue-Green-1.jpg','BlueGreen-1.jpg','blue green-2.jpg'];
  const p=offlinePage(1);await p.view.loadFolder(names.map(n=>entry(n)));
  const groupOf=n=>p.state.files.get(n).group;
  assert.notEqual(groupOf(names[0]),groupOf(names[1]));
  assert.equal(groupOf(names[1]),groupOf(names[2]));
  const q=offlinePage(2);await q.view.loadFolder(names.map(n=>entry(n)));
  q.view.addColor('BlueGreen');
  q.$('grid').onchange({target:{dataset:{check:names[0]},checked:true}});
  q.$('batch-color').value='infer';q.$('fixed-slot').value='MAIN';q.$('apply-fixed').onclick();
  assert.match(q.$('notice').textContent,/无法确定颜色/);
  assert.equal(q.state.marks.size,0);
  q.view.addColor('Blue-Green');q.$('apply-fixed').onclick();
  assert.equal(q.state.marks.get(names[0]).color,'Blue-Green');
  assert.deepEqual([...q.state.extra],['BlueGreen','Blue-Green']);
});

test('v2 replacement preview validates the resulting basename inside its original folder',async()=>{
  const page=offlinePage(2),file=entry('one.png');file.webkitRelativePath='ME123/sub/one.png';
  await page.view.loadFolder([file]);page.$('check-all').onchange({target:{checked:true}});
  const run=(mode,find,replacement)=>{
    page.$('replace-mode').value=mode;page.$('find-text').value=find;page.$('replace-text').value=replacement;
    page.$('replace-preview').onclick();
  };
  run('plain','one','front/red');
  assert.match(page.$('notice').textContent,/非法文件名/);
  assert.equal(page.state.preview,null);
  run('regex','(one)','../$1');
  assert.match(page.$('notice').textContent,/非法文件名/);
  run('plain','one','front-red');
  assert.equal(page.state.preview.rows[0].target,'sub/front-red.png');
});

test('v2 prompts only after a change to the saved selection and keeps marking undo independent',async()=>{
  const p=offlinePage(2), files=['a.png','b.png'].map(n=>entry(n));await p.view.loadFolder(files);
  const select=(name,checked)=>p.$('grid').onchange({target:{dataset:{check:name},checked}});
  const all=checked=>p.$('check-all').onchange({target:{checked}});
  const save=async()=>{await p.$('draft-button').onclick();assert.equal(p.state.dirty,false);};
  p.$('clear-checks').onclick();assert.equal(p.state.dirty,false);
  select('a.png',true);assert.equal(p.state.dirty,true);await save();
  select('a.png',true);assert.equal(p.state.dirty,false);
  all(true);assert.equal(p.state.dirty,true);await save();
  all(true);assert.equal(p.state.dirty,false);
  select('a.png',false);assert.equal(p.state.dirty,true);await save();
  p.$('clear-checks').onclick();assert.equal(p.state.dirty,true);
  let prompted=0;p.view.confirm=()=>{prompted++;return false;};
  await p.view.loadFolder([entry('different.png')]);assert.equal(prompted,1);assert.equal(p.state.files.size,2);
  await save();all(false);assert.equal(p.state.dirty,false);assert.equal(p.state.history.length,0);
});

test('v2 prevents an unresolved or refused SKU from exporting marks under a different product',async()=>{
  const p=offlinePage(2,{version:'r1',source:{name:'Test'},all_colors:[],sku_lookup:{'sku-b':{spu:'ME2'}},
    products:{ME1:{colors:{Red:['B012345671']}},ME2:{colors:{Blue:['B012345672']}}}});
  await p.view.loadFolder([entry('one.png')]);
  const input=p.$('sku-input'),lookup=p.$('sku-button');
  input.value='ME1';lookup.onclick();p.view.toggle('one.png');
  for(const raw of ['ME2','unknown']){
    input.value=raw;
    p.$('preview-button').onclick();
    assert.equal(p.$('preview-dialog').open,undefined);
    await p.$('draft-button').onclick();
    assert.equal(p.downloads.length,0);
    assert.match(p.$('notice').textContent,/款号尚未绑定/);
    lookup.onclick();
    assert.equal(input.value,'ME1');
    assert.equal(p.state.pin.product,'ME1');
  }
  input.value='sku-b';p.view.applyProduct(false);
  assert.equal(input.value,'ME1');
  assert.match(p.$('notice').textContent,/商品未切换/);
  await p.$('draft-button').onclick();
  const saved=JSON.parse(await p.downloads.at(-1).text());
  assert.equal(saved.product,'ME1');
  assert.deepEqual(saved.catalog_snapshot.colors,{Red:['B012345671']});
  p.$('clear-all').onclick();
  input.value='sku-b';lookup.onclick();
  assert.equal(input.value,'ME2');
  p.view.toggle('one.png');p.$('preview-button').onclick();await p.$('confirmed-export').onclick();
  const switched=JSON.parse(await p.downloads.at(-1).text());
  assert.equal(switched.product,'ME2');
  assert.deepEqual(switched.catalog_snapshot.colors,{Blue:['B012345672']});
});

test('undoing a v2 import restores exactly the previous checkbox selection, including an empty selection',async()=>{
  const inputs=['one.png','two.png'].map(name=>entry(name));
  const incoming=offlinePage(2);
  await incoming.view.loadFolder(inputs);incoming.view.addColor('Blue');incoming.view.toggle('two.png');
  const check=(p,path,checked)=>p.$('grid').onchange({target:{dataset:{check:path},checked}});
  check(incoming,'two.png',true);await incoming.$('draft-button').onclick();
  const fromDisk=JSON.parse(await incoming.downloads[0].text());
  for(const prior of [[],['one.png']]){
    const current=offlinePage(2);await current.view.loadFolder(inputs);
    current.view.addColor('Red');current.view.toggle('one.png');
    for(const name of prior)check(current,name,true);
    await restore(current,fromDisk);
    assert.deepEqual([...current.state.checked],['two.png']);
    current.$('undo-button').onclick();
    assert.deepEqual([...current.state.checked],prior);
    assert.deepEqual([...current.state.marks.keys()],['one.png']);
    assert.equal(current.state.active,'Red');
    await current.$('draft-button').onclick();
    assert.deepEqual(JSON.parse(await current.downloads[0].text()).ui.checked,prior);
  }
});
