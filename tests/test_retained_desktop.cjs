const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');
const LayoutV3 = require('../app/assets/order-model-v3.js');
const LayoutV31 = require('../app/assets/order-model-v31.js');

function fixture(version, api, usePageGuard=false) {
  const source = readFileSync(path.join(__dirname, `../app/assets/app-${version}.js`), 'utf8');
  const section = (start, end) => {
    const offset = source.indexOf(start);
    return source.slice(offset, source.indexOf(end, offset));
  };
  const elements = new Map();
  const $ = id => {
    if (!elements.has(id)) elements.set(id, {hidden: true,
      addEventListener(name, handler) { this[name] = handler; },
      cancelControl:{disabled:false},
      querySelector(selector) {
        return selector === '.recent-refresh-warning' ? this.recentWarning : this.cancelControl;
      },
      append(warning) { this.recentWarning = warning; },
    });
    return elements.get(id);
  };
  const draft = {session_id: 'draft', revision: 3, product: 'ME123'};
  const S = {session: draft, files: [{id:'photo', color:'Red', position:3}], extra: [], history: [],
    saved: 0, dirty: 0, job: {task_id:'batch', status:'package-failed', session_id:draft.session_id}};
  const view = {$, S, api, esc:String, window:{confirm() {return false;}},
  document:{addEventListener() {}, createElement() { return {}; }},
  guarded: fn => fn, render() {}, renderResult() {}, recent: async () => {}, remember() {
    S.history.push({product:S.session.product, files:S.files.map(file=>({...file})), extra:[...S.extra], active:S.active});
  }, changed() { S.dirty++; S.preview = null; }, busy(value) { $('busy').hidden = !value; },
  setSession(state) { S.session = state; S.files = state.files; S.saved = S.dirty = 0; },
  async pollJob(id) { await api('/api/task/' + id); }, clearTimeout() {}, setTimeout() {}, notice() {}};
  const naming = version === 'v31' ? section('function outputVersion(', 'function renderResult(') : '';
  vm.runInNewContext([
    'let saveTimer, saveQueue=Promise.resolve();', naming,
    section('function unavailableCatalog(', 'function notice('),
    section('function batchRunning(', 'function titleOf('),
    usePageGuard ? section('function guarded(', "$('open-folder').onclick") : '',
    section('function change(', 'async function flush('),
    section('async function flush(', 'async function recent('),
    section('async function syncCatalog(', 'function setSession('),
    section('async function loadSession(', 'async function openFolder('),
    section('async function execute(', 'async function downloadOrder('),
    section("$('undo-layout').onclick", "$('colors').onclick"),
    section("$('recent').onclick", "document.querySelectorAll('[data-close]')"),
    version==='v31' ? 'let packPreview=null,packInspecting=false;\n'+source.slice(source.indexOf('async function inspectOutput(')) : '',
  ].join('\n'), view);
  return {S, $, view, evaluate: code => vm.runInNewContext(code, view), section,
    startup: source.split(/\r?\n/).find(line => line.startsWith("(async()=>{busy(true,'正在载入本机工具…')")),
    openRecent: session => $('recent').onclick({target:{closest:()=>({dataset:{session}})}}),
    action: jobAction => $('result').onclick({target:{closest: () => ({dataset:{jobAction}})}})};
}

for (const version of ['v3','v31']) {
  const stale = version==='v3' ? '页面数据已过期，请刷新任务后重试' : '页面数据已过期，请重新载入任务';
  test(`${version} reopens the last draft before the optional recent list replies`, async () => {
    let reply;
    const draft = {session_id:'last', revision:4, files:[{id:'photo',position:3,color:'Red'}]};
    const h = fixture(version, async route => {
      if (route === '/api/recent') return new Promise(resolve => { reply = resolve; });
      if (route === '/api/settings') return {};
      if (route === '/api/catalog') return {products:{}};
      if (route === '/api/session/last') return draft;
      assert.fail(route);
    });
    h.S.session = null;
    h.view.window.desktopDraft = {last: () => draft.session_id};
    h.view.BOOT = {};
    h.view.history = {replaceState() {}};
    h.view.location = {pathname:'/'};
    h.evaluate(h.section('async function recent(', 'async function syncCatalog('));
    const startup = h.evaluate(h.startup);
    await new Promise(resolve => setImmediate(resolve));
    const restored = h.S.session;
    const released = h.$('busy').hidden;
    reply([]);
    await startup;
    assert.equal(restored, draft);
    assert.equal(released, true);
  });

  test(`${version} preserves a completed undo while its recent list is delayed and fails`, async () => {
    let rejectList;
    const notes = [];
    const restored = {session_id:'draft', revision:4, files:[{id:'photo',position:4,color:'Red'}]};
    const h = fixture(version, async route => {
      if (route === '/api/undo') return restored;
      if (route === '/api/task/batch') return {task_id:'batch', status:'undone', session_id:'draft'};
      if (route === '/api/recent') return new Promise((resolve, reject) => { rejectList = reject; });
      assert.fail(route);
    });
    h.view.notice = message => notes.push(message);
    h.evaluate(h.section('async function recent(', 'async function syncCatalog('));
    const undo = h.action('undo');
    const outcome = undo.catch(error => error);
    await new Promise(resolve => setImmediate(resolve));
    const working = h.S.working;
    const busy = h.$('busy').hidden;
    rejectList(Error('synthetic history failure'));
    assert.equal(await outcome, undefined);
    assert.equal(h.S.session, restored);
    assert.equal(h.S.job.status, 'undone');
    assert.equal(working, false);
    assert.equal(busy, true);
    assert.deepEqual(notes, []);
    assert.match(h.$('recent').recentWarning.textContent, /synthetic history failure/);
  });

  test(`${version} submits an ambiguous SKU unchanged and keeps the currently saved product`, async () => {
    const requests = [];
    const h = fixture(version, async (route, body) => {
      assert.equal(route, '/api/save');
      requests.push(body.product);
      if (body.product === 'Me123') throw Error('找不到唯一款号/SKU：Me123');
      const product = body.product === 'mE124-red-s' ? 'ME124' : body.product;
      return {revision:body.revision+1, product, files:h.S.files};
    });
    h.S.catalog = {products:{ME123:{}, me123:{}, ME124:{}}, sku_lookup:{}};
    const input = h.$('sku-input');
    input.value = ' Me123 ';
    await assert.rejects(h.$('sku-button').onclick(), /找不到唯一款号/);
    assert.equal(h.S.session.product, 'ME123');
    assert.equal(h.S.session.revision, 3);
    assert.equal(h.S.history.length, 0);
    h.S.dirty++;
    await h.view.flush();
    assert.equal(h.S.session.product, 'ME123');
    input.value = 'mE124-red-s';
    await h.$('sku-button').onclick();
    assert.deepEqual(requests, ['Me123','ME123','mE124-red-s']);
    assert.equal(h.S.session.product, 'ME124');
    assert.equal(input.value, 'ME124');
  });

  test(`${version} displays the same restored product that layout undo saves`, async () => {
    const products=[];
    const h = fixture(version, async (route, body) => {
      assert.equal(route, '/api/save');
      products.push(body.product);
      return {revision:body.revision+1, product:body.product};
    });
    const input=h.$('sku-input');
    input.value='ME124';
    await h.$('sku-button').onclick();
    assert.equal(h.S.session.product,'ME124');
    assert.equal(input.value,'ME124');
    h.S.preview={preview_id:'old'};
    h.S.files=[{id:'photo',color:'Red',position:6}];
    await h.$('undo-layout').onclick();
    assert.equal(input.value,'ME123');
    assert.equal(h.S.preview,null);
    assert.equal(h.S.files[0].position,3);
    await h.view.flush();
    assert.equal(input.value,h.S.session.product);
    assert.deepEqual(products,['ME124','ME123']);
  });

  test(`${version} locks layout while awaiting run admission and releases on rejection`, async () => {
    for (const rejected of [false,true]) {
      let acceptRun, rejectRun;
      const routes=[];
      const h=fixture(version, async (route,body) => {
        routes.push(route);
        if(route==='/api/run') {
          assert.equal(body.preview_id,'confirmed');
          assert.equal(h.S.working,true);
          return new Promise((resolve,reject)=>{acceptRun=resolve;rejectRun=reject;});
        }
        assert.equal(route,'/api/task/batch');
        assert.equal(h.S.working,true);
      });
      h.$('preview-dialog').close=()=>{};
      h.S.preview={preview_id:'confirmed'};
      const executing=h.view.execute();
      assert.throws(()=>h.view.change(()=>[]), /请等待/);
      await h.view.execute();
      assert.equal(h.S.files.length,1);
      if(rejected) {
        rejectRun(Error('synthetic rejection'));
        await assert.rejects(executing,/synthetic rejection/);
      } else {
        acceptRun({task_id:'batch',session_id:'draft'});
        await executing;
      }
      assert.equal(h.S.working,false);
      assert.deepEqual(routes,rejected?['/api/run']:['/api/run','/api/task/batch']);
      h.view.change(()=>[]);
      assert.equal(h.S.files.length,0);
    }
  });

  test(`${version} keeps unsaved edits until the user explicitly reloads the stale draft`, async () => {
    const fresh = {session_id:'draft',revision:4,product:'ME123',files:[{id:'photo',color:'Red',position:8}]};
    const calls=[];
    let approved=false, confirmations=0;
    const h=fixture(version,async route=>{
      calls.push(route);
      if(route==='/api/save') throw Error(stale);
      if(route==='/api/session/draft') return fresh;
      if(route==='/api/catalog') return {products:{}};
      assert.fail('Unexpected '+route);
    });
    h.view.window.confirm=message=>{assert.match(message,/放弃.*尚未保存/);confirmations++;return approved;};
    h.view.change(()=>[{id:'photo',color:'Red',position:5}]);
    await assert.rejects(h.view.flush(), Error(stale));
    await assert.rejects(h.view.loadSession('draft'), Error(stale));
    await assert.rejects(h.openRecent('other-draft'), Error(stale));
    await h.openRecent('draft');
    assert.equal(confirmations,1);
    assert.equal(h.S.files[0].position,5);
    assert.notEqual(h.S.dirty,h.S.saved);
    approved=true;
    await h.openRecent('draft');
    assert.equal(confirmations,2);
    assert.equal(h.S.session,fresh);
    assert.equal(h.S.files[0].position,8);
    assert.equal(h.S.dirty,h.S.saved);
    assert.deepEqual(calls,['/api/save','/api/save','/api/save','/api/save','/api/save','/api/session/draft','/api/catalog']);
  });

  test(`${version} keeps edits after a non-conflict save failure and ignores a late catalog`, async () => {
    let saved=false, deliver;
    const h=fixture(version,async route=>{
      if(route==='/api/save') {
        if(!saved)throw Error('磁盘无法写入草稿');
        return {revision:4,product:'ME123'};
      }
      if(route==='/api/session/draft') return {session_id:'draft',revision:4,product:'ME123',files:[]};
      if(route==='/api/catalog') return new Promise(resolve=>{deliver=resolve;});
      assert.fail('Unexpected '+route);
    });
    h.view.window.confirm=()=>assert.fail('a normal save failure must never offer to discard');
    h.view.change(()=>[{id:'photo',color:'Red',position:6}]);
    await assert.rejects(h.openRecent('draft'),/无法写入/);
    assert.equal(h.S.files[0].position,6);
    saved=true;
    const pending=h.openRecent('draft');
    await new Promise(resolve=>setImmediate(resolve));
    const other={session_id:'other',revision:1,files:[{id:'other'}]};
    h.view.setSession(other);
    h.S.catalog={products:{OTHER:{}}};
    deliver({products:{EARLIER:{}}});
    await pending;
    assert.equal(h.S.session,other);
    assert.deepEqual(h.S.catalog,{products:{OTHER:{}}});
  });

  test(`${version} flushes the newest layout before retry or undo and stops on conflict`, async () => {
    for (const action of ['retry', 'undo']) {
      for (const fail of [true,false]) {
        const routes = [];
        const h = fixture(version, async (route, body) => {
          routes.push(route);
          if (route === '/api/save') {
            assert.equal(body.layout[0].position, 3);
            if (fail) throw Error('页面数据已过期，请重新载入任务');
            return {revision:4, product:'ME123'};
          }
          if (route === '/api/' + action) {
            assert.equal(h.S.session.revision, 4);
            assert.equal(body.job_id, 'batch');
            return {...h.S.session, files:h.S.files, task_id:'batch'};
          }
          assert.equal(route, '/api/task/batch');
          return {task_id:'batch', session_id:'draft', status:'organized'};
        });
        h.S.dirty++;
        if (fail) await assert.rejects(h.action(action), /请重新载入任务/);
        else await h.action(action);
        assert.deepEqual(routes, fail ? ['/api/save'] : ['/api/save','/api/' + action,'/api/task/batch']);
        assert.equal(h.S.files[0].position, 3);
        assert.equal(h.S.saved, fail ? 0 : h.S.dirty);
        assert.equal(h.S.working, false);
        assert.equal(h.$('busy').hidden, true);
      }
    }
  });
}

test('v31 opens the ZIP directory belonging to the batch visible in the window', async () => {
  const calls = [];
  const h = fixture('v31', async (route, body) => { calls.push({route, body:JSON.parse(JSON.stringify(body))}); });
  h.S.job.zip_output = 'C:\\temp\\ZIP-0123456789ab';
  await h.action('open');
  h.S.job.zip_output = 'C:/temp/ZIP-abcdef012345';
  await h.action('open');
  await h.action('images');
  delete h.S.job.zip_output;
  await h.action('open');
  assert.deepEqual(calls.map(({body}) => body), [{job_id:'batch', version:'ZIP-0123456789ab'},
    {job_id:'batch', version:'ZIP-abcdef012345'}, {job_id:'batch', which:'images'}, {job_id:'batch'}]);
});

for(const version of ['v3','v31'])test(version+' binds the report returned by the first SKU save and only applies it to that draft', async () => {
  for(const switchDraft of [false,true]) {
    const calls=[];
    let deliver;
    const h=fixture(version,async(route,body)=>{
      calls.push(route);
      if(route==='/api/save') {
        assert.equal(body.product,'known-sku');
        return {product:'ME124',revision:4,catalog_version:'report'};
      }
      if(route==='/api/catalog?version=report')return new Promise(resolve=>{deliver=resolve;});
      assert.fail('Unexpected '+route);
    });
    h.S.catalog={version:null,products:{}};
    h.S.session.product='';
    h.$('sku-input').value='known-sku';
    const saving=h.$('sku-button').onclick();
    await new Promise(resolve=>setImmediate(resolve));
    assert.equal(h.S.session.catalog_version,'report');
    const otherCatalog={version:'other-report',products:{OTHER:{}}};
    if(switchDraft){h.view.setSession({session_id:'other',files:[]});h.S.catalog=otherCatalog;}
    const pinned={version:'report',products:{ME124:{colors:{Purple:[]}}}};
    deliver(pinned);
    await saving;
    assert.deepEqual(calls,['/api/save','/api/catalog?version=report']);
    assert.equal(h.S.catalog,switchDraft?otherCatalog:pinned);
    if(!switchDraft){assert.equal(h.$('sku-input').value,'ME124');assert.match(h.$('products').innerHTML,/ME124/);}
  }
});

test('v31 assigns separate boards and drop targets to exact color spellings', () => {
  const source=readFileSync(path.join(__dirname,'../app/assets/app-v31.js'),'utf8');
  const first='Blue-Green',second='Blue Green';
  const files=[{id:'a',supported:true,color:first,position:1},{id:'b',supported:true,color:second,position:2}];
  const S={files,session:{},catalog:{products:{}},extra:[]};
  const createElement=tag=>{
    const parts=new Map(),children=[];
    return {tag,children,dataset:{},style:{setProperty(){}},append(child){children.push(child);},querySelectorAll(){return [];},
      querySelector(selector){if(!parts.has(selector))parts.set(selector,createElement(selector));return parts.get(selector);}};
  };
  const dom=vm.createContext({S,M:LayoutV31,paint(){},reconcile(){},imageCard:file=>file,boardCache:new Map(),document:{createElement}});
  vm.runInContext(source.slice(source.indexOf('function productColors('),source.indexOf('function remember('))+
    source.slice(source.indexOf('function colorBoard('),source.indexOf('function render(){')),dom);
  assert.deepEqual(Array.from(dom.palette()),[first,second]);
  const a=dom.colorBoard(first),b=dom.colorBoard(second);
  assert.notEqual(a,b);
  assert.notEqual(a.id,b.id);
  assert.equal(a.querySelector('.slots').children[0].dataset.color,first);
  assert.equal(b.querySelector('.slots').children[0].dataset.color,second);
  assert.equal(dom.colorBoard(first),a);
  const changed=LayoutV31.drop(files,'a',second,1);
  assert.deepEqual(changed.map(file=>[file.color,file.position]),[[second,1],[second,2]]);
});

test('v31 clear, toggle, insert and swap only act within the exact selected color', () => {
  const hyphen='Blue-Green',space='Blue Green';
  const files=[{id:'h',supported:true,color:hyphen,position:1},
    {id:'s',supported:true,color:space,position:2},{id:'spare',supported:true,color:space,position:null}];
  const positions=rows=>rows.map(row=>[row.color,row.position]);
  assert.deepEqual(positions(LayoutV31.clear(files,hyphen)),[[hyphen,null],[space,2],[space,null]]);
  assert.deepEqual(positions(LayoutV31.toggle(files,'spare',space)),[[hyphen,1],[space,2],[space,1]]);
  for(const behavior of ['insert','swap']) {
    assert.deepEqual(positions(LayoutV31.drop(files,'spare',space,1,behavior)),[[hyphen,1],[space,2],[space,1]]);
  }
  assert.deepEqual(positions(LayoutV31.drop(files,'spare',space,2,'insert')),[[hyphen,1],[space,3],[space,2]]);
  assert.deepEqual(positions(LayoutV31.drop(files,'spare',space,2,'swap')),[[hyphen,1],[space,null],[space,2]]);
  assert.throws(()=>LayoutV31.batch(files,['spare'],2,space),/同色位置已被占用/);
});

test('v3 exposes both color spellings and clears only the selected spelling', () => {
  const files=[{color:'Blue-Green',position:1},{color:'BlueGreen',position:2}];
  const app=readFileSync(path.join(__dirname,'../app/assets/app-v3.js'),'utf8');
  const view=vm.createContext({S:{files,catalog:{products:{}},session:{},extra:[]}});
  vm.runInContext(app.slice(app.indexOf('function productColors('),app.indexOf('function remember(')),view);
  assert.equal(LayoutV3.key('Blue-Green'),LayoutV3.key('BlueGreen'));
  assert.deepEqual(Array.from(view.palette()),['Blue-Green','BlueGreen']);
  assert.notEqual(view.boardId('Blue-Green'),view.boardId('BlueGreen'));
  assert.deepEqual(LayoutV3.clear(files,'Blue-Green').map(row=>row.position),[null,2]);
  assert.deepEqual(LayoutV3.clear(files,'BlueGreen').map(row=>row.position),[1,null]);
  assert.deepEqual(LayoutV3.clear(files).map(row=>row.position),[null,null]);
  assert.deepEqual(files.map(row=>row.position),[1,2]);
});

test('v31 locks and saves a dirty draft before sending the reviewed ZIP confirmation', async () => {
  for (const failedSave of [false,true]) {
    let saved, admitted;
    const requests=[];
    const h=fixture('v31',async (route, body)=>{
      requests.push(route);
      if(route==='/api/output/preview'){
        assert.equal(body.job_id,'batch');
        return {preview_id:'reviewed',images_dir:'synthetic',image_count:1,changes:{added:[],removed:[],changed:[]}};
      }
      if(route==='/api/save'){
        assert.equal(body.layout[0].position,6);
        return new Promise((resolve,reject)=>{saved=failedSave ? () => reject(Error('synthetic save error')) : () => resolve({revision:4,product:'ME123'});});
      }
      assert.equal(h.S.working,true);
      if(route==='/api/output/package'){
        assert.equal(body.preview_id,'reviewed');
        return new Promise(resolve=>{admitted=()=>resolve({task_id:'batch',session_id:'draft'});});
      }
      assert.equal(route,'/api/task/batch');
    });
    const dialog=h.$('pack-dialog');
    dialog.showModal=()=>{dialog.open=true;};dialog.close=()=>{dialog.open=false;};
    h.view.change(()=>[{id:'photo',color:'Red',position:6}]);
    await h.action('pack');
    assert.equal(dialog.open,true);
    const applying=h.$('pack-apply').onclick();
    const settled=applying.catch(error=>error);
    assert.equal(h.S.working,true);
    assert.throws(()=>h.view.change(()=>[]),/请等待/);
    await h.openRecent('other-draft');
    assert.equal(dialog.open,true);
    assert.deepEqual(requests,['/api/output/preview','/api/save']);
    saved();
    if(failedSave){
      assert.match((await settled).message,/synthetic save error/);
      assert.equal(dialog.open,true);
      assert.equal(h.S.files[0].position,6);
      assert.notEqual(h.S.dirty,h.S.saved);
    }else{
      await new Promise(resolve=>setImmediate(resolve));
      assert.equal(h.S.working,true);
      assert.equal(dialog.open,true);
      await h.$('pack-apply').onclick();
      await h.openRecent('other-draft');
      admitted();
      await applying;
      assert.equal(dialog.open,false);
      assert.equal(h.S.files[0].position,6);
      assert.equal(h.S.dirty,h.S.saved);
      assert.deepEqual(requests,['/api/output/preview','/api/save','/api/output/package','/api/task/batch']);
    }
    assert.equal(h.S.working,false);
  }
});

test('v31 does not dispatch a reviewed ZIP after the user cancels during the save', async () => {
  let finishSave;
  const routes=[];
  const h=fixture('v31',async route=>{
    routes.push(route);
    if(route==='/api/output/preview')
      return {preview_id:'reviewed',images_dir:'synthetic',image_count:1,changes:{added:[],removed:[],changed:[]}};
    assert.equal(route,'/api/save');
    return new Promise(resolve=>{finishSave=()=>resolve({revision:4,product:'ME123'});});
  });
  const dialog=h.$('pack-dialog');
  dialog.showModal=()=>{dialog.open=true;};dialog.close=()=>{dialog.open=false;};
  h.view.change(()=>[{id:'photo',color:'Red',position:7}]);
  await h.action('pack');
  const confirm=h.$('pack-apply').onclick();
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(dialog.cancelControl.disabled,false);
  dialog.close();
  finishSave();
  await confirm;
  assert.deepEqual(routes,['/api/output/preview','/api/save']);
  assert.equal(h.S.saved,h.S.dirty);
  assert.equal(h.S.files[0].position,7);
  assert.equal(h.S.working,false);
});

test('v31 keeps one inspection and holds the ZIP submission lock across earlier request failures',async()=>{
  const previews=[],outputErrors=[],calls=[];
  let save,admit;
  const nextEvent=()=>new Promise(resolve=>setImmediate(resolve));
  const h=fixture('v31',async(route,body)=>{
    calls.push(route);
    if(route==='/api/open-output')return new Promise((_,reject)=>outputErrors.push(()=>reject(Error('output unavailable'))));
    if(route==='/api/output/preview')return new Promise(resolve=>previews.push(id=>resolve({
      preview_id:id,images_dir:'synthetic',image_count:1,changes:{added:[],removed:[],changed:[]},
    })));
    if(route==='/api/save')return new Promise(resolve=>{save=()=>resolve({revision:4,product:'ME123'});});
    if(route==='/api/output/package'){
      assert.equal(body.preview_id,'new-review');
      return new Promise(resolve=>{admit=()=>resolve({task_id:'batch',session_id:'draft'});});
    }
    assert.equal(route,'/api/task/batch');
  },true);
  const dialog=h.$('pack-dialog');
  dialog.showModal=()=>{dialog.open=true;};dialog.close=()=>{dialog.open=false;};
  const earlier=[h.action('open'),h.action('images'),h.action('open')];
  const inspecting=h.action('pack');
  await nextEvent();
  outputErrors[0]();await earlier[0];
  assert.equal(h.$('busy').hidden,false);
  h.view.busy(false); // A separately finishing task can also release the shared overlay.
  const repeat=h.action('pack');
  await nextEvent();
  assert.equal(previews.length,1);
  await repeat;
  previews[0]('first-review');await inspecting;
  dialog.close();await nextEvent();
  assert.equal(dialog.open,false);

  const deliberate=h.action('pack');
  await nextEvent();
  assert.equal(previews.length,2);
  previews[1]('new-review');await deliberate;
  assert.equal(dialog.open,true);
  h.S.dirty++;
  const applying=h.$('pack-apply').onclick();
  await nextEvent();
  outputErrors[1]();await earlier[1];
  assert.equal(h.S.working,true);
  assert.throws(()=>h.view.change(()=>[]),/请等待/);
  await h.openRecent('other');
  save();await nextEvent();
  outputErrors[2]();await earlier[2];
  assert.equal(h.S.working,true);
  await h.$('pack-apply').onclick();
  admit();await applying;
  assert.equal(dialog.open,false);
  assert.equal(h.S.working,false);
  assert.equal(calls.filter(route=>route==='/api/output/package').length,1);
  assert.equal(calls.includes('/api/session/other'),false);
});

for (const version of ['v3','v31']) {
  test(version+' keeps the previous SKU out of new output while a different candidate is visible', async () => {
    const h = fixture(version, async route => assert.fail('unexpected '+route));
    h.$('sku-input').value = 'other';
    h.S.preview = {preview_id:'approved',action:'package'};
    await assert.rejects(h.view.execute(), /确认款号/);
    assert.equal(h.S.working,undefined);
    h.$('sku-input').value = ' ME123 ';
    assert.doesNotThrow(()=>h.view.requireOutputProduct('package'));
    h.$('sku-input').value = '';
    assert.doesNotThrow(()=>h.view.requireOutputProduct('organize'));
  });

  test(version+' opens the recent draft and its batch after the pinned report becomes unavailable', async () => {
    const historical = {session_id:'historical', revision:1, files:[], product:'ME123',catalog_version:'old',last_job:'batch'};
    const job = {session_id:'historical',task_id:'batch',status:'organized'};
    const h = fixture(version, async route => {
      if (route === '/api/session/historical') return historical;
      if (route === '/api/catalog?version=old') throw Error('missing report');
      if (route === '/api/task/batch') return job;
      assert.fail('unexpected '+route);
    });
    h.S.catalog = {version:'current',products:{UNRELATED:{}}};
    h.$('sku-input').value = 'ME123';
    await h.openRecent('historical');
    assert.equal(h.S.session,historical);
    assert.equal(h.S.job,job);
    assert.equal(h.$('products').innerHTML,'');
    assert.match(h.S.catalog.reportError,/missing report/);
    assert.throws(()=>h.view.requireOutputProduct('package'),/报告暂时无法读取/);
  });
}


test('v31 report switch keeps an in-flight preview or catalog from replacing a newer draft',async()=>{
  for(const late of ['preview','catalog','none']){
    let resolveLate;
    const calls=[];
    const h=fixture('v31',async(route,body)=>{
      calls.push(route);
      if(route==='/api/catalog-switch/preview'){
        assert.equal(body.session_id,'draft');
        const preview={session_id:'draft',revision:3,version:'new',source:{name:'new.csv'},changes:{}};
        if(late==='preview')await new Promise(resolve=>{resolveLate=resolve;});
        return preview;
      }
      if(route==='/api/catalog-switch/apply')return {session_id:'draft',revision:4,catalog_version:'new',files:[]};
      if(route==='/api/catalog?version=new'){
        if(late==='catalog')await new Promise(resolve=>{resolveLate=resolve;});
        return {version:'new',products:{}};
      }
      assert.fail(route);
    });
    const source=readFileSync(path.join(__dirname,'../app/assets/app-v31.js'),'utf8');
    const handlers=source.slice(source.indexOf('function reportMappingChanges('),source.indexOf('function reportSelection('))+source.slice(source.indexOf("$('switch-catalog').onclick"),source.indexOf('async function inspectOutput('));
    vm.runInNewContext('let switchPreview=null;\n'+handlers,h.view);
    const dialog=h.$('switch-dialog');dialog.showModal=()=>{dialog.open=true;};dialog.close=()=>{dialog.open=false;};
    const next={session_id:'other',revision:1,files:[]};
    const switching=h.$('switch-catalog').onclick();
    if(late==='preview'){
      await new Promise(resolve=>setImmediate(resolve));
      assert.equal(h.$('busy').hidden,false);
      await h.openRecent('unrelated');
      h.view.setSession(next);resolveLate();await switching;
      assert.equal(dialog.open,undefined);
      assert.deepEqual(calls,['/api/catalog-switch/preview']);
    }else{
      await switching;
      assert.equal(dialog.open,true);
      const applying=h.$('switch-apply').onclick();
      if(late==='catalog'){
        await new Promise(resolve=>setImmediate(resolve));
        assert.equal(h.$('busy').hidden,false);
        await h.$('switch-apply').onclick();
        h.view.setSession(next);h.S.catalog={version:'other'};resolveLate();
      }
      await applying;
      assert.equal(h.S.session.session_id,late==='catalog'?'other':'draft');
      assert.equal(h.S.catalog.version,late==='catalog'?'other':'new');
      assert.deepEqual(calls,['/api/catalog-switch/preview','/api/catalog-switch/apply','/api/catalog?version=new']);
    }
    assert.equal(h.S.working,false);
  }
});


for(const version of ['v3','v31']){
  test(version+' rejects buttons linked to a different draft',async()=>{
    const h=fixture(version,async route=>assert.fail('unexpected '+route));
    h.S.job={task_id:'A',session_id:'A-session',status:'package-failed'};
    for(const button of ['open','retry','undo',...(version==='v31'?['images','pack']:[])])await h.action(button);
  });
  test(version+' imports a same-directory draft with its own batch and ignores late batch lookups',async()=>{
    for(const late of [false,true]){
      let deliver;
      const restored={session_id:'second',revision:8,files:[],product:'ME1',root:'C:/synthetic/ME1',last_job:'next'};
      const job={task_id:'next',session_id:'second',status:'organized'};
      const h=fixture(version,async(route)=>{
        if(route==='/api/import'||route==='/api/session/second')return {...restored};
        if(route==='/api/catalog')return {products:{}};
        if(route==='/api/task/next'){
          if(late)await new Promise(resolve=>{deliver=resolve;});
          return job;
        }
        assert.fail('unexpected '+route);
      });
      const source=readFileSync(path.join(__dirname,'../app/assets/app-'+version+'.js'),'utf8');
      h.view.apiJson=(route,body)=>h.view.api(route,JSON.parse(body));
      vm.runInNewContext(source.slice(source.indexOf("$('import-file').onchange"),source.indexOf("$('recent').onclick")),h.view);
      const target={files:[{text:async()=>'{"format_version":3}'}],value:'confirmed.json'};
      const importing=h.$('import-file').onchange({target});
      await new Promise(resolve=>setImmediate(resolve));
      if(late){
        assert.equal(typeof deliver,'function');
        h.view.setSession({session_id:'third',revision:0,files:[]});h.S.job=null;deliver();
      }
      await importing;
      assert.equal(h.S.session.session_id,late?'third':'second');
      assert.equal(h.S.job,late?null:job);
      assert.equal(target.value,'');
    }
  });
}


test('v3 keeps a newly bound report revision after the pinned lookup fails and retries it on the next save',async()=>{
  const h=fixture('v3',async(route,body)=>{
    if(route==='/api/save')return {revision:body.revision+1,product:'ME1',catalog_version:'first'};
    if(route==='/api/catalog?version=first'){
      if(!available)throw Error('synthetic read error');
      return {version:'first',products:{ME1:{colors:{Blue:['B000000094']}}}};
    }
    assert.fail(route);
  });
  let available=false;
  h.S.session.product='';h.S.catalog={version:'old',products:{OLD:{}}};h.$('sku-input').value='ME1';
  await h.$('sku-button').onclick();assert.equal(h.S.session.revision,4);assert.equal(h.S.session.catalog_version,'first');
  assert.match(h.S.catalog.reportError,/synthetic read error/);assert.equal(h.$('products').innerHTML,'');
  assert.throws(()=>h.view.requireOutputProduct('package'),/报告暂时无法读取/);
  available=true;await h.view.flush();assert.equal(h.S.catalog.version,'first');assert.ok(h.S.catalog.products.ME1.colors.Blue);
});
