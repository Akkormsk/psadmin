// Exercise the actual shared script with deterministic browser state; no dependencies.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const script = fs.readFileSync('static/core/navigation.js', 'utf8');
const storage = new Map();
function page(href, {current = null, back = null, y = 0, user = '1'} = {}) {
  const events = {}, listeners = {};
  const location = new URL(href, 'https://test.example');
  const node = spec => spec && {dataset: spec.dataset, href: spec.href,
    addEventListener: (key, fn) => { listeners[key] = fn; }};
  const currentNode = node(current), backNode = node(back);
  const window = {scrollY: y, addEventListener: (key, fn) => {events[key] = fn;},
    scrollTo: (_, value) => { window.scrollY = value; }};
  vm.runInNewContext(script, {
    URL, URLSearchParams, location, window,
    document: {currentScript:{dataset:{navigationUser:user}}, readyState:'complete',
      querySelector: key => key === '[data-navigation-current]' ? currentNode : backNode},
    sessionStorage:{getItem:key=>storage.get(key)||null,setItem:(key,v)=>storage.set(key,v),removeItem:key=>storage.delete(key)},
    requestAnimationFrame: fn => fn(),
  });
  return {window, events, listeners, back:backNode};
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
