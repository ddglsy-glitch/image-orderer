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
  const elements=new Map(),downloads=[],documentEvents=new Map();
  const $ = id => {
    if(id==='catalog-data')return catalog?{textContent:JSON.stringify(catalog)}:null;
    if(!elements.has(id))elements.set(id,{value:'',addEventListener(name,fn){this['on'+name]=fn;},showModal(){this.open=true;},close(){this.open=false;}});
    return elements.get(id);
  };
  let blob;
  const view=vm.createContext({
    HTMLInputElement:class {},
    document:{getElementById:$,querySelectorAll:()=>[],querySelector:()=>null,addEventListener(name,handler){documentEvents.set(name,handler);},body:{append(){}},
      createElement(){return {click(){downloads.push(blob);},remove(){}};}},
    window:{addEventListener(){}},confirm:()=>true,structuredClone,crypto:webcrypto,Blob,setTimeout(){},clearTimeout(){},
    URL:{createObjectURL(value){blob=value;return 'blob:local';},revokeObjectURL(){}},
    Image:class{set src(value){if(value)queueMicrotask(()=>this.onload());}},
  });
  vm.runInContext(source,view);
  return {$,view,downloads,documentEvents,state:vm.runInContext('state',view)};
}

const pngSignature = [0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a];
const jpgSignature = [0xff, 0xd8, 0xff, 0xe0];
const bmpSignature = [0x42, 0x4d];
const imageSignatures = {png:pngSignature, jpg:jpgSignature, jpeg:jpgSignature, bmp:bmpSignature};

function entry(name, sample=1) {
  return {name,webkitRelativePath:'ME123/'+name,size:1,lastModified:1,arrayBuffer:async()=>Uint8Array.of(sample).buffer,
    slice(start, end) {
      const signature = imageSignatures[this.name.split('.').at(-1).toLowerCase()] || [];
      return new Blob([Uint8Array.from(signature).slice(start, end)]);
    }};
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

test('offline pages keep a stable file order for equal natural numbers', async () => {
  const expected = ['Red-01.jpg', 'Red-1.jpg', 'Red-2.jpg', 'Red-10.jpg'];
  for (const version of [1, 2]) {
    for (const names of [expected, [...expected].reverse()]) {
      const page = offlinePage(version);
      await page.view.loadFolder(names.map(name => entry(name)));
      assert.deepEqual([...page.state.files.keys()], expected);
      if (version === 1) {
        page.view.command('append');
        assert.deepEqual([...page.state.groups[0].order], expected);
      }
    }
  }
});

test('offline pages read bounded image headers and allow marking only matching formats', async () => {
  for (const version of [1, 2]) {
    const page = offlinePage(version);
    const inputs = ['Red-1.jpg', 'Red-2.PNG', 'Red-3.BMP', 'Red-4.JPEG', 'Red-5.jpg'];
    const checked = [];
    await page.view.loadFolder(inputs.map(name => ({
      ...entry(name),
      arrayBuffer() { throw Error('load must not buffer the whole image'); },
      slice(start, end) {
        checked.push([name, start, end]);
        const signature = name === inputs[4] ? pngSignature : imageSignatures[name.split('.').at(-1).toLowerCase()];
        return new Blob([Uint8Array.from(signature).slice(start, end)]);
      }
    })));
    assert.deepEqual(checked, inputs.map(name => [name, 0, 8]));
    assert.deepEqual(inputs.map(name => page.state.files.get(name).valid), [true, true, true, true, false]);
    assert.match(page.state.files.get(inputs[4]).problem, /图片格式与扩展名不一致/);
    if (version === 2) page.view.addColor('Red');
    for (const name of inputs) page.view.toggle(name);
    const selected = version === 1 ? page.state.groups[0].order : page.state.marks.keys();
    assert.deepEqual([...selected], inputs.slice(0, 4));
  }
});


test('v1 applies an order template only when the selected target files are usable', async () => {
  const page = offlinePage(1);
  const inputs = ['Red-1.jpg', 'Red-2.jpg', 'Blue-1.jpg', 'Blue-2.jpg', 'Green-1.jpg', 'Green-2.jpg'];
  await page.view.loadFolder(inputs.map(name => {
    const file = entry(name);
    if (name === 'Blue-1.jpg' || name === 'Green-2.jpg') {
      file.slice = () => new Blob([Uint8Array.from(pngSignature)]);
    }
    return file;
  }));
  const groups = Object.fromEntries(page.state.groups.map(group => [group.label, group]));
  page.view.toggle('Blue-2.jpg');
  page.view.toggle('Red-1.jpg');
  page.view.exclude('Red-2.jpg');
  page.$('groups').onclick({target:{closest:() => ({dataset:{group:groups.Red.id}})}});
  page.view.command('template');
  page.$('template-targets').querySelectorAll = () => [groups.Blue, groups.Green].map(group => ({value:group.id}));
  page.$('apply-template').onclick();

  assert.deepEqual([...groups.Blue.order], ['Blue-2.jpg']);
  assert.deepEqual([...groups.Blue.excluded], []);
  assert.deepEqual([...groups.Green.order], ['Green-1.jpg']);
  assert.deepEqual([...groups.Green.excluded], ['Green-2.jpg']);
  assert.match(page.$('template-result').textContent, /Blue.*Blue-1\.jpg.*未修改/);
  assert.match(page.$('template-result').textContent, /Green.*已套用/);
});

test('v1 refreshes the confirmed colors and disables export after applying a template', async () => {
  const page = offlinePage(1);
  await page.view.loadFolder(['Red-1.jpg', 'Red-2.jpg', 'Blue-1.jpg', 'Blue-2.jpg'].map(name => entry(name)));
  const colors = Object.fromEntries(page.state.groups.map(group => [group.label, group]));
  const choose = color => page.$('groups').onclick({target:{closest:() => ({dataset:{group:colors[color].id}})}});
  choose('Red');
  page.view.toggle('Red-2.jpg');
  page.view.toggle('Red-1.jpg');
  page.view.command('confirm');
  choose('Blue');
  page.view.toggle('Blue-1.jpg');
  page.view.toggle('Blue-2.jpg');
  page.view.command('confirm');
  assert.equal(page.$('export-button').disabled, false);

  choose('Red');
  page.view.command('template');
  page.$('template-targets').querySelectorAll = () => [{value:colors.Blue.id}];
  page.$('apply-template').onclick();

  assert.deepEqual([...colors.Blue.order], ['Blue-2.jpg', 'Blue-1.jpg']);
  assert.equal(colors.Blue.confirmed, false);
  assert.equal(page.$('export-button').disabled, true);
  assert.match(page.$('progress').textContent, /1 \/ 2 个颜色已确认/);
  assert.match(page.$('groups').innerHTML, /待确认/);
  assert.match(page.$('template-result').textContent, /Blue.*已套用/);
});

test('v2 accepts a first folder after choosing a manual color', async () => {
  const page = offlinePage(2);
  const original = entry('Blue-1.jpg');
  let prompts = 0;
  page.view.confirm = () => {prompts++; return false;};
  page.view.addColor('Blue');

  await page.$('folder-input').onchange({target:{files:[original],value:'original'}});
  assert.equal(prompts, 0);
  assert.equal(page.state.active, 'Blue');
  assert.ok(page.state.files.has(original.name));

  page.view.toggle(original.name);
  const replacement = {...entry('Blue-2.jpg'),webkitRelativePath:'Other/Blue-2.jpg'};
  await page.$('folder-input').onchange({target:{files:[replacement],value:'replacement'}});
  assert.equal(prompts, 1);
  assert.equal(page.state.marks.get(original.name).color, 'Blue');
});

test('v2 protects saved active color and slot display without discarding confirmed layout', async () => {
  const page = offlinePage(2);
  const image = entry('Red-1.jpg');
  await page.view.loadFolder([image]);
  page.view.addColor('Blue');
  page.view.addColor('Red');
  page.view.toggle(image.name);
  page.$('preview-button').onclick();
  page.$('preview-dialog').close();
  const preview = page.state.preview;
  await page.$('draft-button').onclick();
  assert.equal(page.state.dirty, false);

  const choose = color => page.$('colors').onclick({target:{closest:() => ({dataset:{color}})}});
  choose('Red');
  assert.equal(page.state.dirty, false);
  choose('Blue');
  assert.equal(page.state.dirty, true);
  assert.equal(page.state.preview, preview);
  let prompts = 0;
  page.view.confirm = () => { prompts++; return false; };
  await page.view.loadFolder([entry('Red-2.jpg')]);
  assert.equal(prompts, 1);
  assert.ok(page.state.files.has(image.name));
  await page.$('draft-button').onclick();

  page.$('display-mode').onchange({target:{value:'numbers'}});
  assert.equal(page.state.dirty, false);
  page.$('display-mode').onchange({target:{value:'slots'}});
  assert.equal(page.state.dirty, true);
  assert.equal(page.state.preview, preview);
  await page.$('draft-button').onclick();
  const saved = JSON.parse(await page.downloads.at(-1).text());
  assert.deepEqual([saved.ui.active, saved.ui.display, saved.ui.marks[0][0]], ['Blue', 'slots', image.name]);
  assert.equal(page.state.dirty, false);
  page.view.addColor('Red');
  assert.equal(page.state.dirty, true, 'choosing an existing color in the library also changes the saved preference');
  assert.equal(page.state.preview, preview);
});

test('undoing a v2 mark preserves later color and display changes', async () => {
  const page = offlinePage(2);
  const image = entry('Red-1.jpg');
  await page.view.loadFolder([image]);
  page.view.addColor('Red');
  page.view.toggle(image.name);
  page.view.addColor('Blue');
  const display = page.$('display-mode');
  display.value = 'slots';
  display.onchange({target:display});
  page.$('undo-button').onclick();

  assert.equal(page.state.marks.size, 0);
  assert.equal(page.state.active, 'Blue');
  assert.equal(page.state.display, 'slots');
  assert.equal(page.$('display-mode').value, 'slots');
  await page.$('draft-button').onclick();
  const saved = JSON.parse(await page.downloads.at(-1).text());
  assert.deepEqual(saved.ui.extra, ['Red', 'Blue']);
  assert.equal(saved.ui.active, 'Blue');
  assert.equal(saved.ui.display, 'slots');
});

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

test('v2 preserves native identities as exact integers across restore, marking, export and undo',async()=>{
  const page=offlinePage(2),name='Red-1.jpg',source=entry(name);
  const incoming=async text=>page.view.importFile({text:async()=>text});
  const exportDraft=async()=>{
    await page.$('draft-button').onclick();
    return page.downloads.at(-1).text();
  };
  const wide='18446744073709551615';
  await page.view.loadFolder([source]);
  page.view.addColor('Red');
  page.view.toggle(name);
  const plain=await exportDraft();
  assert.ok(!plain.includes('"file_id"'));
  const native=plain.replace('"size": 1','"file_id": [451, '+wide+'], "size": 1');
  await incoming(native);
  page.$('preview-button').onclick();
  await page.$('confirmed-export').onclick();
  const confirmed=await page.downloads.at(-1).text();
  const exact=new RegExp('"file_id"\\s*:\\s*\\[\\s*451,\\s*'+wide+'\\s*\\]');
  assert.match(confirmed,exact);
  assert.equal(JSON.parse(confirmed).kind,'confirmed');
  page.view.toggle(name);
  assert.match(await exportDraft(),exact);
  for(const damaged of [native.replace(wide,'-5'),native.replace('"size": 1','"size": 2')]){
    const history=page.state.history.length;
    await incoming(damaged);
    assert.match(page.$('notice').textContent,/导入失败/);
    assert.equal(page.state.history.length,history);
    assert.match(await exportDraft(),exact);
  }
  await incoming(plain);
  assert.ok(!(await exportDraft()).includes('"file_id"'));
  page.view.undo();
  assert.match(await exportDraft(),exact);
  await page.view.loadFolder([{...source,webkitRelativePath:'other/'+name}]);
  assert.ok(!(await exportDraft()).includes('"file_id"'));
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

test('v2 rejects Windows device aliases in normal and advanced previews and preserves legal lookalikes',async()=>{
  const page=offlinePage(2), leaf='one.png';
  await page.view.loadFolder([entry(leaf)]);
  page.$('check-all').onchange({target:{checked:true}});
  page.$('replace-mode').value='plain';page.$('find-text').value='one';
  for(const stem of ['COM¹','lpT² .proof','COM³','CONin$','conOUT$ .detail','nUL .part']){
    page.state.marks.set(leaf,{color:stem,position:1});
    page.$('preview-button').onclick();
    assert.equal(page.state.preview,null,stem);assert.match(page.$('notice').textContent,/非法文件名/);
    page.$('replace-text').value=stem;page.$('replace-preview').onclick();
    assert.equal(page.state.preview,null,stem);assert.match(page.$('notice').textContent,/非法文件名/);
  }
  for(const stem of ['COM⁴','COM10','LPT0','.LPT¹','COM¹-front','CONOUT$x']){
    page.state.marks.set(leaf,{color:stem,position:1});page.$('preview-button').onclick();
    assert.equal(page.state.preview.rows[0].target,stem+'-1.png');
    page.$('replace-text').value=stem;page.$('replace-preview').onclick();
    assert.equal(page.state.preview.rows[0].target,stem+'.png');
  }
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

test('v2 only clears ordinary mark undo after a real product switch', async () => {
  const catalog = {version:'0123456789abcdef', source:{name:'Test'}, all_colors:[],
    sku_lookup:{'sku-a':{spu:'ME1'}}, products:{
      ME1:{colors:{Red:['B012345671']}}, ME2:{colors:{Blue:['B012345672']}}
    }};
  const page = offlinePage(2,catalog);
  const file = entry('one.png');
  await page.view.loadFolder([file]);
  const choose = product => {
    page.$('sku-input').value = product;
    page.$('sku-button').onclick();
  };
  choose('ME1');
  page.view.toggle(file.name);
  choose('sku-a');
  page.$('undo-button').onclick();
  assert.equal(page.state.marks.size, 0);
  assert.equal(page.state.product, 'ME1');

  page.view.toggle(file.name);
  await page.$('draft-button').onclick();
  const redDraft = JSON.parse(await page.downloads.at(-1).text());
  page.$('clear-all').onclick();
  choose('ME2');
  page.$('undo-button').onclick();
  assert.equal(page.state.product, 'ME2');
  assert.equal(page.state.marks.size, 0);
  assert.equal(page.state.active, 'Blue');

  await restore(page,redDraft);
  assert.equal(page.state.product, 'ME1');
  assert.equal(page.state.marks.get(file.name).color, 'Red');
  page.$('undo-button').onclick();
  assert.equal(page.state.product, 'ME2');
  assert.equal(page.state.marks.size, 0);
  assert.equal(page.state.active, 'Blue');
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


test('sequential marking above PT99 preserves the original mark and a restorable draft', async () => {
  const inputs = ['last.png','other.png'].map(name=>entry(name));
  const p=offlinePage(2);
  await p.view.loadFolder(inputs);
  p.view.addColor('Red');
  p.state.checked.add('last.png');
  p.$('batch-color').value='active';
  p.$('fixed-slot').value='PT99';
  p.$('apply-fixed').onclick();
  p.view.addColor('Blue');
  p.view.toggle('other.png');
  p.view.addColor('Red');
  const history=p.state.history.length;
  p.view.toggle('other.png');
  assert.equal(p.state.marks.get('other.png').color,'Blue');
  assert.equal(p.state.history.length,history);
  assert.match(p.$('notice').textContent,/PT99/);
  await p.$('draft-button').onclick();
  const restored=offlinePage(2);await restored.view.loadFolder(inputs);
  await restore(restored,JSON.parse(await p.downloads[0].text()));
  assert.equal(restored.state.marks.get('last.png').position,100);
  assert.equal(restored.state.marks.get('other.png').position,1);
  const older=JSON.parse(await p.downloads[0].text());
  older.groups[0].slots['other.png']='PT100';
  older.groups[0].order.push('other.png');older.groups.pop();
  older.ui.marks.find(([name])=>name==='other.png')[1]={color:'Red',position:101,method:'sequence'};
  await restore(restored,older);
  assert.equal(restored.state.marks.get('other.png').position,101);
  assert.match(restored.$('notice').textContent,/旧草稿含超过 PT99/);
  restored.$('preview-button').onclick();assert.equal(restored.state.preview,null);
  restored.view.toggle('other.png');
  restored.$('preview-button').onclick();assert.equal(restored.state.preview.rows.length,1);
});


test('v2 reports both conflicting marked colors before confirmation and preserves draft and rename-only editing',async()=>{
  for(const [first,second] of [['Blue-Green','BlueGreen'],['Straße-Blau','STRASSEBLAU']]){
    const p=offlinePage(2),inputs=['one.png','two.png'].map(n=>entry(n));
    await p.view.loadFolder(inputs);
    p.view.addColor(first);p.view.toggle('one.png');p.view.addColor(second);
    p.$('preview-button').onclick();
    assert.equal(p.state.preview.rows.length,1);
    p.$('preview-dialog').close();
    p.state.checked.add('two.png');p.$('batch-color').value='active';
    p.$('fixed-slot').value='PT01';p.$('apply-fixed').onclick();
    p.$('preview-button').onclick();
    assert.equal(p.state.preview,null);
    assert.ok(p.$('notice').textContent.includes(first)&&p.$('notice').textContent.includes(second));
    await p.$('draft-button').onclick();
    const recovered=offlinePage(2);await recovered.view.loadFolder(inputs);await restore(recovered,JSON.parse(await p.downloads[0].text()));
    assert.deepEqual([...recovered.state.marks.values()].map(m=>m.color),[first,second]);
    p.$('replace-mode').value='plain';p.$('find-text').value='two';p.$('replace-text').value='back';
    p.$('replace-preview').onclick();
    assert.equal(p.state.preview.rows[0].target,'back.png');
  }
});

test('v2 preserves a report-only package order across editing, export, and undo of a different binding',async()=>{
  const old='0abcdef123456789',current='123456789abcdef0';
  const catalog={version:current,source:{name:'latest.csv'},all_colors:[],sku_lookup:{},
    products:{ME123:{colors:{Blue:['B000000002']}},ME2:{colors:{Green:['B000000003']}}}};
  const page=offlinePage(2,catalog);
  const file=entry('Red-1.jpg');
  await page.view.loadFolder([file]);
  const currentDraft=await page.view.manifest('draft');
  const order={format:'glassbox-image-order',format_version:2,kind:'confirmed',operation:'pack-only',
    folder_name:'ME123',product:'ME123',catalog_version:old,unmarked_policy:'keep',
    files:currentDraft.files,groups:[{id:'g0',label:'Red',order:[file.name],excluded:[],
      slots:{[file.name]:'MAIN'},confirmed:true,confirmed_at:'2026-01-01'}],untouched:[]};
  await restore(page,order);
  assert.equal(page.state.catalogVersion,old);
  assert.equal(page.state.pin,null);
  assert.match(page.$('source-note').textContent,new RegExp(old));
  assert.ok(!page.$('colors').innerHTML.includes('Blue'));
  page.$('sku-button').onclick();
  page.view.toggle(file.name);page.view.toggle(file.name);
  page.$('preview-button').onclick();await page.$('confirmed-export').onclick();
  let exported=JSON.parse(await page.downloads.at(-1).text());
  assert.equal(exported.catalog_version,old);assert.equal(exported.catalog_snapshot,null);
  await restore(page,exported);
  await restore(page,currentDraft);
  assert.equal(page.state.catalogVersion,current);assert.equal(page.state.pin.version,current);
  page.$('undo-button').onclick();
  assert.equal(page.state.catalogVersion,old);assert.equal(page.state.pin,null);
  page.$('clear-all').onclick();await page.$('draft-button').onclick();
  exported=JSON.parse(await page.downloads.at(-1).text());
  assert.equal(exported.catalog_version,old);assert.equal(exported.groups.length,0);
  await restore(page,{...order,product:''});
  await page.view.loadFolder([file]);
  assert.equal(page.state.product,'');assert.equal(page.state.catalogVersion,old);
  await page.view.loadFolder([{...file,webkitRelativePath:'NoSKU/'+file.name}]);
  assert.equal(page.state.catalogVersion,null);assert.equal(page.state.pin,null);
  page.$('sku-input').value='ME2';page.view.applyProduct();
  exported=await page.view.manifest('draft');
  assert.equal(exported.catalog_version,current);assert.equal(exported.catalog_snapshot.product,'ME2');
});

test('v2 rejects invalid or contradictory report versions before replacing the draft',async()=>{
  const page=offlinePage(2);
  await page.view.loadFolder([entry('Red-1.jpg')]);page.view.addColor('Red');page.view.toggle('Red-1.jpg');
  const draft=await page.view.manifest('draft');
  const old='0abcdef123456789';
  const pin={version:old,product:'ME123',colors:{Red:['B000000001']}};
  for(const fields of [
    {catalog_version:'unknown'}, {catalog_version:5},
    {catalog_version:null,catalog_snapshot:pin}, {catalog_version:old,catalog_snapshot:{...pin,version:'123456789abcdef0'}},
    {catalog_version:old,catalog_snapshot:{...pin,product:'ME2'}}, {catalog_version:old,catalog_snapshot:{...pin,colors:null}},
  ]){
    const previous=page.state.marks;
    await restore(page,{...draft,product:'ME123',...fields});
    assert.match(page.$('notice').textContent,/导入失败.*(版本|快照)无效/);
    assert.equal(page.state.marks,previous);assert.equal(page.state.catalogVersion,null);
  }
  delete draft.catalog_version;delete draft.catalog_snapshot;await restore(page,draft);
  assert.equal(page.state.marks.size,1);assert.equal((await page.view.manifest('draft')).catalog_version,null);
});

test('v2 SKU fallback follows the original report across Unicode spellings and keeps exact selectors usable',async()=>{
  const p=offlinePage(2,{version:'v',source:{},all_colors:[],sku_lookup:{},
    products:{'Maße':{colors:{Red:[]}},MASSE:{colors:{Blue:[]}},'I':{colors:{}},'ı':{colors:{}}}});
  assert.equal(p.view.resolve('masse'),null);
  assert.equal(p.view.resolve('Maße'),'Maße');assert.equal(p.view.resolve('MASSE'),'MASSE');
  assert.equal(p.view.resolve('i'),'I');
});


test('offline undo cannot change or discard marks while an export is hashing its inventory',async()=>{
  for(const version of [1,2]){
    let finishRead;
    const file=entry('Red-1.png'),p=offlinePage(version);
    file.arrayBuffer=()=>new Promise(resolve=>{finishRead=()=>resolve(Uint8Array.of(1).buffer);});
    await p.view.loadFolder([file]);if(version===2)p.view.addColor('Red');
    p.view.toggle(file.name);
    const exporting=p.$('draft-button').onclick();
    assert.equal(p.state.busy,true);
    const undo=()=>p.documentEvents.get('keydown')({ctrlKey:true,key:'z',target:{tagName:'BUTTON'},preventDefault(){}});
    undo();
    const marked=()=>version===1?p.state.groups[0].order.length:p.state.marks.size;
    assert.equal(marked(),1);
    finishRead();await exporting;
    const saved=JSON.parse(await p.downloads[0].text());assert.deepEqual(saved.groups[0].order,[file.name]);
    undo();assert.equal(marked(),0);assert.equal(p.state.dirty,true);
  }
});


test('changing a saved v2 product binding protects the new mapping even before a photo is marked',async()=>{
  const p=offlinePage(2,{version:'r',source:{},all_colors:[],sku_lookup:{},products:{
    ME123:{colors:{Red:[]}},ME2:{colors:{Blue:[]}}}});
  await p.view.loadFolder([entry('front.png')]);assert.equal(p.state.product,'ME123');
  assert.equal(p.state.dirty,false);
  await p.$('draft-button').onclick();
  p.$('sku-input').value='ME2';p.view.applyProduct(false);
  assert.equal(p.state.product,'ME2');assert.equal(p.state.dirty,true);
  let asked=0;p.view.confirm=()=>{asked++;return false;};
  const different=entry('another.png');different.webkitRelativePath='Other/another.png';
  await p.view.loadFolder([different]);assert.equal(asked,1);assert.equal(p.state.product,'ME2');
  await p.$('draft-button').onclick();assert.equal(p.state.dirty,false);
  const saved=JSON.parse(await p.downloads.at(-1).text());assert.equal(saved.catalog_snapshot.product,'ME2');
});


test('v1 keeps punctuation-only prefixes unassigned and restores the other color marks',async()=>{
  const p=offlinePage(1),names=['_-1.jpg','_-2.jpg','Blue-Green-1.jpg'],files=names.map(n=>entry(n));
  await p.view.loadFolder(files);
  assert.deepEqual([...p.state.groups].map(g=>g.label),['Blue-Green']);
  assert.equal(p.state.files.get(names[0]).group,null);
  p.view.toggle(names[2]);await p.$('draft-button').onclick();
  const draft=JSON.parse(await p.downloads[0].text());
  assert.deepEqual(draft.unassigned,names.slice(0,2));
  const q=offlinePage(1);await q.view.loadFolder(files);await restore(q,draft);
  assert.deepEqual([...q.state.groups[0].order],[names[2]]);
  const older=structuredClone(draft);
  older.groups.push({id:'old',parent:'',label:'_',order:[names[0]],excluded:[names[1]]});
  older.membership[names[0]]=older.membership[names[1]]='old';older.unassigned=[];
  await restore(q,older);
  assert.match(q.$('notice').textContent,/待分组/);
  assert.deepEqual([...q.state.groups[0].order],[names[2]]);
  assert.equal(q.state.files.get(names[0]).group,null);
  assert.equal(q.state.dirty,true);
  await q.$('draft-button').onclick();
  assert.deepEqual(JSON.parse(await q.downloads[0].text()).unassigned,names.slice(0,2));
  const v2=offlinePage(2);await v2.view.loadFolder(files);
  await restore(v2,older);
  assert.match(v2.$('notice').textContent,/未标记/);
  assert.deepEqual([...v2.state.marks.keys()],[names[2]]);
  assert.equal(v2.state.dirty,true);
  older.groups[0].label='_';
  await restore(q,older);assert.match(q.$('notice').textContent,/导入失败/);
});

test('v2 refuses a replacement that removes a whole basename and keeps valid partial deletions',async()=>{
  const p=offlinePage(2),one=entry('Red.jpg');one.webkitRelativePath='ME123/sub/Red.jpg';
  await p.view.loadFolder([one]);p.$('check-all').onchange({target:{checked:true}});
  for(const [mode,pattern] of [['plain','Red'],['regex','^.*$']]){
    p.$('replace-mode').value=mode;p.$('find-text').value=pattern;p.$('replace-text').value='';
    p.$('replace-preview').onclick();
    assert.equal(p.state.preview,null);
    assert.match(p.$('notice').textContent,/sub\/Red\.jpg/);
    assert.notEqual(p.$('preview-dialog').open,true);
    await p.$('confirmed-export').onclick();assert.equal(p.downloads.length,0);
  }
  p.$('replace-mode').value='plain';p.$('find-text').value='ed';p.$('replace-preview').onclick();
  assert.equal(p.state.preview.rows[0].target,'sub/R.jpg');
});
test('v1 choosing the existing color keeps a nested group, its confirmed positions and exclusions', async () => {
  const page=offlinePage(1);
  page.$('assign-label').focus=()=>{};
  const pic=(sub, name)=>({...entry(name),webkitRelativePath:'ME123/'+sub+'/'+name});
  await page.view.loadFolder([pic('A','Red-1.jpg'),pic('B','Red-2.jpg'),pic('B','Red-3.jpg'),pic('B','new.jpg'),pic('C','other.jpg')]);
  const group=[...page.state.groups].find(g=>g.parent==='B');
  page.state.active=group.id;
  page.view.toggle('B/Red-2.jpg');
  page.view.exclude('B/Red-3.jpg');
  page.view.command('confirm');
  assert.equal(group.confirmed,true);
  const previousHistory=page.state.history.length;
  page.view.openAssign('B/Red-2.jpg');
  page.$('assign-save').onclick();
  assert.equal(page.state.files.get('B/Red-2.jpg').group,group.id);
  assert.equal(group.confirmed,true);
  assert.deepEqual([...group.order],['B/Red-2.jpg']);
  assert.deepEqual([...group.excluded],['B/Red-3.jpg']);
  assert.equal(page.state.history.length,previousHistory);
  page.view.openAssign('B/new.jpg');
  page.$('assign-label').value='Red';
  page.$('assign-save').onclick();
  assert.equal(page.state.files.get('B/new.jpg').group,group.id);
  assert.equal(group.confirmed,false);
  page.view.openAssign('C/other.jpg');
  page.$('assign-label').value='Red';
  page.$('assign-save').onclick();
  assert.equal(page.state.files.get('C/other.jpg').group,null);
  assert.match(page.$('notice').textContent,/多个/);
});

test('v2 indexes unselected paths once and keeps case-folded rename conflicts',()=>{
  const page=offlinePage(2);
  const files=Array.from({length:2000},(_,i)=>'nested/'+i+'.jpg');
  const moves=files.slice(0,1000).map((source,i)=>({source,target:files[(i+1)%1000]}));
  page.state.files=new Map(files.map(path=>[path,{}]));
  const fold=page.view.caseFold;
  let calls=0;
  page.view.caseFold=path=>{assert.ok(++calls<=2000,'repeat inventory case folding');return fold(path);};
  page.view.validateRenames(moves);
  assert.equal(calls,2000);
  page.view.caseFold=fold;
  page.state.files.set('nested/Straße.jpg',{});
  assert.throws(()=>page.view.validateRenames([{source:files[0],target:'NESTED/STRASSE.JPG'}]),/未选中/);
  assert.throws(()=>page.view.validateRenames([{source:files[0],target:'ß.JPG'},{source:files[1],target:'ss.jpg'}]),/同名/);
});

test('v2 checks surviving marks and renames before it restores an inferred confirmed slot',async()=>{
  const page=offlinePage(2);
  await page.view.loadFolder(files());
  await restore(page,await legacyExport());
  page.$('preview-button').onclick();
  await page.$('confirmed-export').onclick();
  const order=JSON.parse(await page.downloads[0].text());
  const [first,second]=order.groups[0].order;
  delete order.groups[0].slots[first];
  order.groups[0].slots[second]='PT03';
  order.ui.marks.find(([path])=>path===second)[1].position=4;
  Object.assign(order.renames.find(row=>row.source===second),{slot:'PT03',target:'Red-4.jpg'});
  await restore(page,order);
  assert.equal(page.state.marks.get(first).position,1);
  assert.equal(page.state.marks.get(second).position,4);
  for(const change of [
    data=>{data.ui.marks.find(([path])=>path===first)[1].position=4;},
    data=>{data.renames.find(row=>row.source===first).slot='PT03';},
    data=>{data.renames.find(row=>row.source===first).target='Red-4.png';},
  ]){
    const marks=page.state.marks, history=page.state.history.length, invalid=structuredClone(order);
    change(invalid);await restore(page,invalid);
    assert.match(page.$('notice').textContent,/顺排结果与原标记不一致/);
    assert.equal(page.state.marks,marks);assert.equal(page.state.history.length,history);
  }
  const old=structuredClone(order);
  delete old.groups[0].slots;delete old.ui.marks;
  old.operation='rename-only';old.renames=[{source:first,target:'caption.png'}];
  await restore(page,old);
  assert.deepEqual([...page.state.marks.values()].map(m=>m.position),[1,2]);
});

test('v2 checks explicit slots and every restored UI field before changing the draft',async()=>{
  const page=offlinePage(2),[first,second]=originals;
  await page.view.loadFolder(originals.map(name=>entry(name)));
  page.view.addColor('Red'); page.view.toggle(first); page.view.toggle(second);
  page.$('preview-button').onclick(); await page.$('confirmed-export').onclick();
  const approved=JSON.parse(await page.downloads[0].text());
  await restore(page,approved);
  const history=page.state.history.length, prior=page.state.marks;
  for(const edit of [
    order=>{order.renames[0].slot='PT01';},
    order=>{order.renames[0].target='Red-2.jpg';},
    order=>{order.ui.marks[1][1].position=3;},
    order=>{order.ui='anything';}, order=>{order.ui.extra='Blue';}, order=>{order.ui.extra=[12];},
    order=>{order.ui.active=[];}, order=>{order.ui.display=142;},
    order=>{order.ui.checked={};}, order=>{order.ui.checked=[false];},
    order=>{order.ui.marks='no';}, order=>{order.ui.marks=[[first,{color:5,position:1}]];},
    order=>{order.ui.marks=[[second,{color:'Red',position:'2'}]];}
  ]){
    const broken=structuredClone(approved); edit(broken); await restore(page,broken);
    assert.match(page.$('notice').textContent,/导入失败/);
    assert.equal(page.state.marks,prior);
    assert.equal(page.state.history.length,history);
    assert.deepEqual([...page.state.marks.values()].map(mark=>mark.position),[1,2]);
  }
});

test('v2 confirmed order-and-rename restores exactly the marked and retained inventory',async()=>{
  const page=offlinePage(2),[first,second,loose]=['one.png','two.png','extra.png'];
  await page.view.loadFolder([first,second,loose].map(name=>entry(name)));
  page.view.addColor('Red');page.view.toggle(first);page.view.toggle(second);
  page.$('preview-button').onclick();await page.$('confirmed-export').onclick();
  const order=JSON.parse(await page.downloads[0].text());
  const removeSelected=o=>{
    o.groups[0].order.pop();delete o.groups[0].slots[second];o.untouched.push(second);
  };
  const edits=[
    removeSelected,
    o=>{removeSelected(o);o.renames.pop();}, // A UI mark alone still identifies the omitted photo.
    o=>{removeSelected(o);o.ui.marks.pop();}, // The surviving rename alone identifies it as well.
    o=>o.ui.marks.pop(),o=>{o.ui.marks[1]=o.ui.marks[0];},o=>o.renames.pop(),
    o=>o.renames.push(o.renames[0]),o=>{o.untouched=[];},o=>o.untouched.push(first),
    o=>o.groups[0].excluded.push(second),o=>{o.groups[0].slots[loose]='PT08';},
    o=>{o.groups.push({...o.groups[0],id:'other',order:[],excluded:[loose],slots:{}});o.untouched=[];},
    o=>{o.groups.push({...o.groups[0],label:'Blue',order:[],excluded:[loose],slots:{}});o.untouched=[];},
    o=>{o.groups[0].slots[second]='MAIN';o.renames[1].slot='MAIN';o.renames[1].target='Red-1.png';o.ui.marks[1][1].position=1;}
  ];
  const prior=page.state.marks,history=page.state.history.length;
  for(const change of edits){
    const broken=structuredClone(order);change(broken);await restore(page,broken);
    assert.match(page.$('notice').textContent,/导入失败/);
    assert.equal(page.state.marks,prior);assert.equal(page.state.history.length,history);
  }
  delete order.ui;
  await restore(page,order);
  assert.match(page.$('notice').textContent,/原文件校验通过/);
  page.$('preview-button').onclick();await page.$('confirmed-export').onclick();
  const result=JSON.parse(await page.downloads.at(-1).text());
  assert.deepEqual(result.groups[0].slots,{[first]:'MAIN',[second]:'PT01'});
  assert.deepEqual(result.untouched,[loose]);
  assert.deepEqual(result.renames.map(row=>row.source),[first,second]);
});

test('canceling a replacement still lets the user choose the same manifest or folder again',async()=>{
  for(const version of [1,2]){
    const page=offlinePage(version), files=[entry('Red-1.jpg')];
    await page.view.loadFolder(files);
    if(version===2)page.view.addColor('Red');
    page.view.toggle('Red-1.jpg');
    await page.$('draft-button').onclick();
    const saved=page.downloads[0];
    page.view.toggle('Red-1.jpg');
    let accepted=false,prompts=0;
    page.view.confirm=()=>{prompts++;return accepted;};
    const picker=page.$('import-input');
    const choose=async(input,name,selection)=>{
      if(input.value===name)return; // The native picker fires no change for an identical selection.
      input.value=name;input.files=selection;
      await input.onchange({target:input});
    };
    await choose(picker,'saved.json',[saved]);
    assert.equal(page.state.dirty,true);
    accepted=true;
    await choose(picker,'saved.json',[saved]);
    assert.equal(prompts,2);
    assert.equal(page.state.dirty,false);
    assert.match(page.$('notice').textContent,/原文件校验通过/);
    if(version===1){
      page.view.toggle('Red-1.jpg');
      const folder=page.$('folder-input');
      const next={...entry('Blue-1.jpg'),webkitRelativePath:'ME124/Blue-1.jpg'};
      accepted=false;await choose(folder,'ME124',[next]);
      assert.equal(page.state.folder,'ME123');
      accepted=true;await choose(folder,'ME124',[next]);
      assert.equal(page.state.folder,'ME124');
    }
  }
});
