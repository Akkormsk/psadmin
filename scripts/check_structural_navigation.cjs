// Exercise the actual shared script with deterministic browser state; no dependencies.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const script = fs.readFileSync('static/core/navigation.js', 'utf8');
const storage = new Map();
function page(href, {current = null, back = null, y = 0, user = '1', switcher = false} = {}) {
  const events = {}, listeners = {}, documentEvents = {}, menuEvents = {};
  const menu = switcher ? {open:true, focused:false, contains:target=>target==='inside', addEventListener:(key,fn)=>{menuEvents[key]=fn;}, querySelector:()=>({focus:()=>{menu.focused=true;}})} : null;
  const location = new URL(href, 'https://test.example');
  const node = spec => spec && {dataset: spec.dataset, href: spec.href,
    addEventListener: (key, fn) => { listeners[key] = fn; }};
  const currentNode = node(current), backNode = node(back);
  const window = {scrollY: y, addEventListener: (key, fn) => {events[key] = fn;},
    scrollTo: (_, value) => { window.scrollY = value; }};
  vm.runInNewContext(script, {
    URL, URLSearchParams, location, window,
    document: {currentScript:{dataset:{navigationUser:user}}, readyState:'complete',
      addEventListener: (key,fn) => {documentEvents[key]=fn;},
      querySelector: key => ({'[data-navigation-current]':currentNode,'[data-navigation-back]':backNode,'[data-app-switcher]':menu})[key] || null},
    sessionStorage:{getItem:key=>storage.get(key)||null,setItem:(key,v)=>storage.set(key,v),removeItem:key=>storage.delete(key)},
    requestAnimationFrame: fn => fn(),
  });
  return {window, events, listeners, back:backNode, menu, documentEvents, menuEvents};
}
const collection = (url, scope, remember) => ({dataset:{navigationUrl:url,navigationScope:scope,navigationRemember:remember}});
const parent = (url, scope, remember) => ({href:url,dataset:{navigationScope:scope,navigationRemember:remember}});
const incoming = collection('/tender-selection/?view=list','tenders:incoming','q sort law source all page');
const trading = collection('/tender-selection/?view=kanban','tenders:board','q sort law source all page');
const list = page('/tender-selection/?view=list&q=блокноты&law=fz44&page=2', {current:incoming,y:460});
list.events.pagehide();
page('/tender-selection/?view=kanban&q=other',{current:trading,y:90}).events.pagehide();
const settings = page('/tender-selection/settings/?tab=monitor',{
  back:parent('/tender-selection/?view=list','tenders:incoming','q sort law source all page')});
const restored = new URL(settings.back.href,'https://test.example');
assert.equal(restored.searchParams.get('view'),'list');
assert.equal(restored.searchParams.get('q'),'блокноты');
assert.equal(restored.searchParams.get('law'),'fz44');
assert.equal(restored.searchParams.get('page'),'2');
settings.listeners.click({button:0});
const returned = page(settings.back.href,{current:incoming});
assert.equal(returned.window.scrollY,460);
const isolated = page('/tender-selection/settings/',{user:'2',back:parent('/tender-selection/?view=list','tenders:incoming','q sort law source all page')});
assert.equal(isolated.back.href,'/tender-selection/?view=list');
page('/cash/?date=2026-12-01',{current:collection('/cash/','/cash/','date'),y:300}).events.pagehide();
const differentDate = page('/cash/operations/new/',{back:parent('/cash/?date=2026-12-02','/cash/','date')});
assert.equal(differentDate.back.href,'/cash/?date=2026-12-02');
console.log('PASS: sibling tabs, URL filters, scroll, user isolation and fixed parent context');
const switcherPage = page('/tenders/boards/', {switcher:true});
switcherPage.documentEvents.click({target:'inside'});
assert.equal(switcherPage.menu.open,true);
switcherPage.documentEvents.click({target:'outside'});
assert.equal(switcherPage.menu.open,false);
switcherPage.menu.open=true;
switcherPage.menuEvents.keydown({key:'Escape'});
assert.equal(switcherPage.menu.open,false);
assert.equal(switcherPage.menu.focused,true);
console.log('PASS: global app switcher closes outside and on Escape');

// Execute the existing workspace close functions against a small deterministic
// stack. This protects behavior, not just the old spelling of a JS statement.
const base = fs.readFileSync('templates/base.html', 'utf8');
const removeStart = base.indexOf('function removeToDepth(depth) {');
const removeEnd = base.indexOf('function open(rawUrl, title)', removeStart);
const closeStart = base.indexOf('closeOne: function (refresh) {', removeEnd);
const closeEnd = base.indexOf('closeAll: function () {', closeStart);
assert.ok(removeStart >= 0 && removeEnd > removeStart && closeStart > removeEnd && closeEnd > closeStart);
const closeCode = base.slice(removeStart, removeEnd) + '\nconst api = {' + base.slice(closeStart, closeEnd) + '}; api.closeOne(refresh);';
function closeWorkspace({allow = true, depth = 2, refresh = false} = {}) {
  const state = {removed: 0, history: 0, rootReloads: 0, frameReloads: 0, renders: 0};
  const layers = Array.from({length: depth}, (_, i) => ({
    element: {remove: () => state.removed++},
    frame: {contentWindow: {psConfirmProductLeave: () => i !== depth - 1 || allow,
      scrollY: 0, location: {reload: () => state.frameReloads++}}, addEventListener() {}},
  }));
  vm.runInNewContext(closeCode, {layers, refresh, refreshAfterBack: false,
    historyEnabled: true, browserHistory: {back: () => state.history++},
    renderStack: () => state.renders++, window: {location: {reload: () => state.rootReloads++}}});
  return {...state, depth: layers.length};
}
assert.deepEqual(closeWorkspace({allow:false, refresh:true}), {removed:0, history:0, rootReloads:0, frameReloads:0, renders:0, depth:2});
assert.deepEqual(closeWorkspace(), {removed:1, history:1, rootReloads:0, frameReloads:0, renders:1, depth:1});
assert.deepEqual(closeWorkspace({depth:1, refresh:true}), {removed:1, history:0, rootReloads:1, frameReloads:0, renders:1, depth:0});
assert.deepEqual(closeWorkspace({refresh:true}), {removed:1, history:1, rootReloads:0, frameReloads:1, renders:1, depth:1});
console.log('PASS: workspace Up removes one layer, honors unsaved edits and refreshes the correct parent');
