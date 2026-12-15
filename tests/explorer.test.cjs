// Run with: node --test tests/explorer.test.cjs
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const script = fs.readFileSync(path.join(__dirname, '../static/explorer.js'), 'utf8');
const flush = () => new Promise(resolve => setImmediate(resolve));

test('Details shows saved durations without wrapping hours or inventing missing values', async () => {
  const e = explorer(undefined, {items:[{name:'Long clip',kind:'video',url:'/video',size:10,duration:90061}, {name:'Unknown clip',kind:'video',url:'/video',size:10,duration:null}]});
  await flush();
  const durations = e.elements.explorerItems.children.map(row => row.children[0].children.find(node => node.className === 'item-duration')?.textContent);
  assert.deepEqual(durations, ['25:01:01', '—']);
});

test('switching Search to Details requests durations for the same page', async () => {
  const e = explorer(undefined, {}, {mode:'search', search:'?q=clip&page=2'});
  await flush();
  e.detailsButton.onclick();
  await flush();
  const params = new URL(e.requests.at(-1), 'http://fixture').searchParams;
  assert.deepEqual(['q', 'page', 'details'].map(key => params.get(key)), ['clip', '2', '1']);
});

test('Search sends the selected tag and tag sort with the filename query', async () => {
  const e = explorer(undefined, {}, {mode:'search', search:'?q=clip&sort=tag&tag=Road+Trip', tags:true});
  await flush();
  assert.equal(e.elements.explorerTag.value, 'Road Trip');
  assert.equal(e.elements.explorerSort.value, 'tag');
  const search = new URL(e.requests.find(url => url.startsWith('/api/browse/')), 'http://fixture');
  assert.deepEqual(['q', 'field', 'sort', 'tag'].map(key => search.searchParams.get(key)), ['clip', 'filename', 'tag', 'Road Trip']);
  e.elements.explorerTag.value = '';
  e.elements.explorerTag.onchange();
  await flush();
  const updated = new URL(e.requests.at(-1), 'http://fixture');
  assert.equal(updated.searchParams.get('tag'), '');
});

test('Search restores metadata filters, displays saved details, and sends the sort direction', async () => {
  const item = {name:'Clip.mp4', kind:'video', url:'/video', tags:['Road Trip'],
    metadata:{title:'Northbound', performers:['Ada Strauss', 'Zoë Vale'], studio:'Ridgeway Films'}};
  const e = explorer(undefined, {items:[item]},
    {mode:'search', search:'?q=Ridgeway&field=studio&sort=title&tag=Road+Trip&page=2', tags:true});
  await flush();
  assert.equal(e.elements.explorerSearchField.value, 'studio');
  const metadata = e.elements.explorerItems.children[0].children[0].children[1].children
    .find(node => node.className === 'item-annotations');
  assert.deepEqual(metadata.children.map(node => node.children[1].textContent),
    ['Northbound', 'Ada Strauss, Zoë Vale', 'Ridgeway Films']);

  e.elements.explorerSearchField.value = 'performer';
  e.elements.explorerSearchField.onchange();
  e.elements.sortDirection.onclick();
  await flush();
  const updated = new URL(e.requests.at(-1), 'http://fixture');
  assert.deepEqual(['field', 'sort', 'tag', 'direction', 'page'].map(key => updated.searchParams.get(key)),
    ['performer', 'title', 'Road Trip', 'desc', '1']);
  assert.equal(e.elements.sortDirection.textContent, 'Descending');
});

test('video rows expose one file editor action with an encoded file URL', async () => {
  const item = {name:'Clip #1.mp4',kind:'video',url:'/video',root_index:2,rel:'Folder/Clip #1.mp4',
    mtime:1,selection_token:'signed',tags:['Travel']};
  let selected;
  const e = explorer(undefined, {items:[item]}, {openEditor:item => { selected = item; }});
  await flush();
  const actions = e.elements.explorerItems.children[0].children[1].children;
  assert.equal(actions.length, 2);
  assert.equal(actions[1]['aria-label'], 'Edit file Clip #1.mp4');
  actions[1].onclick();
  assert.equal(selected.details_url, '/api/file-details/2/Folder/Clip%20%231.mp4');
  assert.equal(selected.selection_token, 'signed');
});

function explorer(automaticIndexing, resultOverrides = {}, options = {}) {
  const images = [], checks = [], observers = [], requests = [], timers = new Map();
  let now = 0, timerSequence = 0;
  class Element extends EventTarget {
    constructor(tag) {
      super();
      this.tagName = tag;
      this.children = [];
      this.dataset = {};
      this.style = {setProperty() {}};
      this.classList = {toggle() {}};
      this.isConnected = true;
    }
    append(...children) {
      for (const child of children) {
        if (child.parent) child.parent.children = child.parent.children.filter(node => node !== child);
        child.parent = this; this.children.push(child);
      }
    }
    replaceChildren(...nodes) {
      this.children = [];
      this.append(...nodes.flatMap(node => node.tagName === 'fragment' ? node.children : [node]));
    }
    setAttribute(name, value) { this[name] = value; }
    removeAttribute(name) { delete this[name]; }
    querySelector(tag) { return this.children.find(child => child.tagName === tag); }
    dispatchEvent(event) {
      if (this.tagName === 'img' && event.type === 'load') { this.complete = true; this.naturalWidth = 120; }
      return super.dispatchEvent(event);
    }
  }
  const elements = Object.fromEntries(['explorer', 'explorerItems', 'explorerStatus',
    'explorerQuery', 'explorerSort', 'fileType', 'gridDensity', 'previousPage',
    'nextPage', 'densityControl', 'pageLabel', 'coverage'].map(id => [id, new Element('div')]));
  elements.explorer.dataset = {api:'/api/browse/0/', mode:'browse', root:'0', relative:''};
  if (options.mode) elements.explorer.dataset.mode = options.mode;
  if (options.mode === 'favorites') for (const id of ['favoritesEmpty', 'favoritesEmptyTitle', 'favoritesEmptyDescription', 'favoritesBrowse', 'clearFavoriteFilter', 'explorerPagination']) elements[id] = new Element('div');
  if (options.mode === 'search') for (const id of ['searchContextLabel', 'searchContextLocation', 'searchContextDetails', 'searchScope', 'explorerSearchField', 'sortDirection']) elements[id] = new Element('div');
  if (options.tags) elements.explorerTag = new Element('select');
  if (options.tools) elements.explorerTools = new Element('details');
  if (automaticIndexing !== undefined) {
    elements.explorer.dataset.automaticIndexing = String(automaticIndexing);
    for (const id of ['startIndex', 'pauseIndex', 'indexStatus']) elements[id] = new Element('div');
  }
  const location = {pathname:'/browse/0/', search:options.search || ''};
  location.hash = options.hash || '';
  const history = {pushState:navigate, replaceState:navigate};
  function navigate(data, _title, url) {
    history.state = data;
    if (!url) return;
    const target = new URL(url, 'http://fixture');
    Object.assign(location, {pathname:target.pathname, search:target.search});
  };
  const detailsButton = new Element('button');
  detailsButton.dataset.view = 'details';
  const window = new EventTarget();
  if (options.openEditor) window.LANStreamRename = options.openEditor;
  const media = new EventTarget(); media.matches = !!options.mobile;
  const input = new Element('input');
  const total = new Element('span');
  const jump = {querySelector: selector => selector === 'input' ? input : total};
  window.scrollTo = (_, y) => { window.scrollY = y; };
  if (options.thumbnailCache) window.LANStreamThumbnailCache = options.thumbnailCache;
  vm.runInNewContext(script, {
    document: {
      getElementById: id => elements[id] || null,
      querySelector: selector => selector.startsWith('meta') ? {content:'csrf'} : new Element('div'),
      querySelectorAll: selector => selector === '[data-view]' ? [detailsButton] : selector === '.page-jump' ? [jump] : [],
      createElement: tag => { const node = new Element(tag); if (tag === 'img') images.push(node); return node; },
      createDocumentFragment: () => new Element('fragment'),
    },
    window, location, history, sessionStorage:options.storage,
    localStorage:{getItem:() => null, setItem() {}}, matchMedia:() => media,
    URLSearchParams, AbortController, Date: class extends Date { static now() { return now; } },
    setTimeout: (callback, delay) => {
      const id = ++timerSequence;
      const run = () => { timers.delete(id); callback(); };
      run.at = now + delay; timers.set(id, run); return id;
    },
    clearTimeout: id => timers.delete(id),
    IntersectionObserver: class {
      constructor(callback) { this.callback = callback; this.targets = []; observers.push(this); }
      observe(target) { this.targets.push(target); }
      unobserve() {}
      disconnect() {}
    },
    fetch: async (url, options) => {
      requests.push(url);
      if (url === '/api/tags') return {ok:true, json:async () => ({tags:['Road Trip']})};
      if (url === '/api/favorites' && options.method === 'POST') {
        const data = JSON.parse(options.body);
        resultOverrides.items = (resultOverrides.items || []).filter(item => item.rel !== data.rel);
        resultOverrides.total = resultOverrides.items.length;
        return {ok:true, json:async () => ({favorite:data.enabled})};
      }
      if (url.startsWith('/api/index/')) return {ok:true, json:async () => ({crawls:[]})};
      if (url.startsWith('/ready/')) {
        return new Promise((resolve, reject) => {
          checks.push({signal:options.signal, respond:ready => resolve({ok:true, json:async () => ({ready})})});
          options.signal?.addEventListener('abort', () => reject(Object.assign(new Error(), {name:'AbortError'})), {once:true});
        });
      }
      const page = Number(new URL(url, 'http://fixture').searchParams.get('page'));
      return {ok:true, json:async () => ({page, pages:3, total:206, state:'ready', items:
        Array.from({length:6}, (_, i) => ({name:`Page ${page} clip ${i}`, kind:'video', url:'/video',
          size:10, thumb_url:`/thumbnail/${page}/${i}`, ready_url:`/ready/${page}/${i}`})), ...resultOverrides})};
    },
  });
  return {input, jump, history, location, elements, images, checks, observers, requests, timers, window, media, detailsButton,
    async advance(milliseconds) {
      const end = now + milliseconds;
      while (true) {
        const next = [...timers.values()].filter(run => run.at <= end).sort((a, b) => a.at - b.at)[0];
        if (!next) break;
        now = next.at; next(); await flush();
      }
      now = end; await flush();
    },
    intersect() { const observer = observers.at(-1); observer.callback(observer.targets.map(target => ({target, isIntersecting:true}))); },
  };
}

test('jumping saves the outgoing position for browser Back and keeps filters', async () => {
  const e = explorer(undefined, {pages:12}, {search:'?q=clip&page=3'});
  await flush();
  assert.equal(e.input.max, 12);
  assert.equal(e.jump.querySelector('span').textContent, 'of 12');
  const previous = e.location.search;
  let saved;
  const push = e.history.pushState;
  e.history.pushState = (...args) => { saved = e.history.state; push(...args); };
  e.window.scrollY = 930;
  e.input.valueAsNumber = 10;
  e.jump.onsubmit(new Event('submit'));
  await flush();
  assert.match(e.requests.at(-1), /page=10&q=clip/);
  assert.equal(e.window.scrollY, 0);
  e.location.search = previous;
  e.history.state = saved;
  e.window.dispatchEvent(new Event('popstate'));
  await flush();
  assert.equal(e.window.scrollY, 930);
  assert.equal(e.input.value, 3);
});

test('Up restores the saved folder after scanning without changing fresh visits', async () => {
  let value;
  const storage = {getItem:() => value, setItem:(_, data) => { value = data; }};
  const parent = explorer(undefined, {}, {storage, search:'?page=3&sort=size'});
  await flush();
  parent.window.scrollY = 750;
  parent.window.dispatchEvent(new Event('pagehide'));
  const result = {state:'loading', page:1, pages:0, items:[]};
  const up = explorer(undefined, result, {storage, hash:'#resume-folder'});
  await flush();
  assert.equal(up.jump.hidden, true);
  Object.assign(result, {state:'ready', page:3, pages:4});
  await up.advance(1500);
  assert.match(up.requests.at(-1), /page=3.*sort=size/);
  assert.equal(up.window.scrollY, 750);
  const fresh = explorer(undefined, {}, {storage});
  await flush();
  assert.equal(fresh.input.value, 1);
  assert.equal(fresh.window.scrollY, 0);
});

test('More tools starts collapsed on phones and remains reachable after a breakpoint change', async () => {
  const e = explorer(undefined, {}, {tools:true, mobile:true});
  await flush();
  assert.equal(e.elements.explorerTools.open, false);
  e.elements.explorerTools.open = true;
  e.media.matches = false; e.media.dispatchEvent(new Event('change'));
  assert.equal(e.elements.explorerTools.open, true);
  e.media.matches = true; e.media.dispatchEvent(new Event('change'));
  assert.equal(e.elements.explorerTools.open, false);
});

test('Favorites distinguishes a first-use empty collection from a filter with no matches', async () => {
  const e = explorer(undefined, {items:[],total:0}, {mode:'favorites',search:'?file_type=pictures'});
  await flush();
  assert.equal(e.elements.favoritesEmpty.hidden, false);
  assert.equal(e.elements.favoritesEmptyTitle.textContent, 'No matching favorites');
  assert.equal(e.elements.clearFavoriteFilter.hidden, false);
  assert.equal(e.elements.favoritesBrowse.hidden, true);
  assert.equal(e.elements.explorerPagination.hidden, true);
  e.elements.clearFavoriteFilter.onclick(); await flush();
  assert.equal(e.elements.fileType.value, 'all');
  assert.equal(e.elements.favoritesEmptyTitle.textContent, 'No favorites yet');
  assert.equal(e.elements.favoritesBrowse.hidden, false);
  assert.equal(e.elements.clearFavoriteFilter.hidden, true);
});

test('Favorites shows cached metadata and leaves unavailable values unknown', async () => {
  const e = explorer(undefined, {items:[{name:'Known',kind:'video',url:'/video',size:5662310,duration:12,mtime:1}, {name:'Unavailable',kind:'video',url:'/video',size:null,duration:null,mtime:null}]}, {mode:'favorites'});
  await flush();
  const metadata = e.elements.explorerItems.children.map(row => row.children[0].children.find(node => node.className === 'item-label').children.find(node => node.className === 'item-favorite-meta').children.filter(node => node.tagName === 'dd').map(node => node.textContent));
  assert.equal(metadata[0][0], '5.4 MB');
  assert.equal(metadata[0][1], '00:00:12');
  assert.notEqual(metadata[0][2], '—');
  assert.deepEqual(metadata[1], ['—', '—', '—']);
});

test('Search displays the server-authorized root and folder for its active scope', async () => {
  const e = explorer(undefined, {items:[],scope_context:{root_label:'Media 1',relative:'Café / <notes>',recursive:false}}, {mode:'search',search:'?scope=folder'});
  await flush();
  assert.equal(e.elements.searchContextLocation.textContent, 'Media 1 / Café / <notes>');
  assert.equal(e.elements.searchContextLabel.textContent, 'Searching this folder');
  assert.equal(e.elements.searchContextDetails.textContent, 'Subfolders excluded');
});

test('removing the last Favorite immediately shows first-use guidance', async () => {
  const e = explorer(undefined, {items:[{name:'Clip',kind:'video',url:'/video',rel:'Clip.mp4',root_index:0,favorite:true}],total:1}, {mode:'favorites'});
  await flush();
  const star = e.elements.explorerItems.children[0].children[1].children[0];
  await star.onclick();
  assert.equal(e.elements.explorerItems.children.length, 0);
  assert.equal(e.elements.favoritesEmpty.hidden, false);
  assert.equal(e.elements.favoritesEmptyTitle.textContent, 'No favorites yet');
});

test('empty indexing status reflects whether automatic indexing is enabled', async () => {
  const disabled = explorer(false), enabled = explorer(true);
  await flush();
  assert.equal(disabled.elements.indexStatus.textContent, 'Automatic indexing is disabled. Use Resume / refresh library index to start.');
  assert.equal(enabled.elements.indexStatus.textContent, 'Automatic library indexing is starting.');
});

test('visible thumbnails leave connections available for page navigation', async () => {
  const e = explorer();
  await flush();
  e.intersect();
  assert.equal(e.images.filter(image => image.src).length, 2);
  assert.equal(e.checks.length, 0, 'cached images must load without a readiness round trip');
  e.images[0].dispatchEvent(new Event('load'));
  await flush();
  assert.equal(e.images.filter(image => image.src).length, 3);
  e.images[1].dispatchEvent(new Event('error'));
  await flush();
  assert.equal(e.checks.length, 1, 'a missing image must fall back to readiness checks');
  e.checks[0].respond(false);
  await flush();
  assert.equal(e.images.filter(image => image.src).length, 3, 'waiting for generation must release its slot');
});

test('Next cancels old thumbnails and renders the next page immediately', async () => {
  const e = explorer();
  await flush();
  e.intersect();
  e.images.slice(0, 2).forEach(image => image.dispatchEvent(new Event('error')));
  await flush();
  const oldChecks = [...e.checks];
  assert.equal(oldChecks.length, 2);
  e.elements.nextPage.onclick();
  await flush();
  assert.equal(e.elements.pageLabel.textContent, 'Page 2 of 3');
  assert.ok(oldChecks.every(check => check.signal?.aborted), 'old requests must be aborted');
  assert.equal(e.checks.length, 2, 'old queued checks must not start');
  e.intersect();
  assert.equal(e.images.slice(6).filter(image => image.src).length, 2);
  e.window.dispatchEvent(new Event('pagehide'));
  assert.ok(e.images.every(image => !image.src));
  assert.ok(e.checks.every(check => check.signal.aborted));
});

test('navigation cancels image downloads and scheduled thumbnail retries', async () => {
  const e = explorer();
  await flush();
  e.intersect();
  e.images.slice(0, 2).forEach(image => image.dispatchEvent(new Event('error')));
  await flush();
  e.checks[0].respond(true);
  e.checks[1].respond(false);
  await flush();
  assert.ok(e.images[0].src);
  assert.equal(e.timers.size, 4); // Download/readiness timeouts plus the pending retry.
  e.elements.nextPage.onclick();
  await flush();
  assert.equal(e.images[0].src, undefined);
  const count = e.checks.length;
  for (const callback of e.timers.values()) callback();
  await flush();
  assert.equal(e.checks.length, count, 'retry timers from the previous page must not make requests');
});

test('missing thumbnails appear after generation and stop polling', async () => {
  const e = explorer();
  await flush();
  e.intersect();
  e.images[0].dispatchEvent(new Event('error'));
  await flush();
  assert.equal(e.images[0].hidden, true, 'failed images must keep the placeholder');
  e.checks[0].respond(false);
  await flush();
  assert.equal(e.timers.size, 3); // Two active downloads and one generation retry.
  e.images[1].dispatchEvent(new Event('load'));
  e.images[2].dispatchEvent(new Event('load'));
  await flush();
  e.images[3].dispatchEvent(new Event('load'));
  e.images[4].dispatchEvent(new Event('load'));
  await flush();
  e.images[5].dispatchEvent(new Event('load'));
  await flush();
  const [id, retry] = [...e.timers][0];
  e.timers.delete(id); retry();
  await flush();
  e.checks[1].respond(true);
  await flush();
  e.images[0].dispatchEvent(new Event('load'));
  await flush();
  assert.equal(e.images[0].hidden, false);
  assert.equal(e.checks.length, 2);
  assert.equal(e.timers.size, 0);
});

test('search refresh keeps loaded images while adding matches, but reloads changed media', async () => {
  const rows = [{name:'First', kind:'image', url:'/image', size:10, mtime:1, thumb_url:'/thumbnail/first', ready_url:'/ready/first'}];
  const result = {items:rows, refreshing:true, version:'first'};
  const e = explorer(undefined, result);
  await flush(); e.intersect();
  e.images[0].dispatchEvent(new Event('load'));
  await flush();
  const first = e.images[0];
  rows.push({...rows[0], name:'Second', thumb_url:'/thumbnail/second', ready_url:'/ready/second'});
  result.version = 'second';
  await e.advance(1500);
  await flush(); e.intersect();
  assert.equal(e.images.length, 2, 'loaded images must be reused when new results arrive');
  assert.equal(e.elements.explorerItems.children[0].children[0].children[0].children[0], first);
  assert.equal(first.hidden, false);
  assert.equal(first.src, '/thumbnail/first?v=' + encodeURIComponent(JSON.stringify([undefined, rows[0].mtime, rows[0].size])), 'a directory version change must not reload unchanged media');
  rows[0].mtime = 2;
  await e.advance(1500);
  await flush();
  assert.notEqual(e.elements.explorerItems.children[0].children[0].children[0].children[0], first,
    'changed source metadata must invalidate a loaded image');
});

test('background refresh preserves pending downloads and generation checks without exceeding two slots', async () => {
  const rows = [{name:'First', kind:'image', url:'/image', size:10, mtime:1, thumb_url:'/thumbnail/first', ready_url:'/ready/first'}];
  const result = {items:rows, refreshing:true, version:'first'};
  const e = explorer(undefined, result);
  await flush(); e.intersect();
  const first = e.images[0];
  const oldObserver = e.observers.at(-1), oldPreview = oldObserver.targets[0];
  await e.advance(1500); e.intersect();
  assert.equal(e.images.length, 1, 'background refresh must reuse unfinished images');
  assert.ok(first.src, 'an in-flight download must survive refresh');
  assert.doesNotThrow(() => oldObserver.callback([{target:oldPreview, isIntersecting:true}]),
    'late observer entries must tolerate images moved by refresh');
  first.dispatchEvent(new Event('error')); await flush();
  const check = e.checks[0];
  rows.push(...Array.from({length:3}, (_, i) => ({...rows[0], name:`New ${i}`, thumb_url:`/thumbnail/new/${i}`, ready_url:`/ready/new/${i}`})));
  await e.advance(1500); e.intersect();
  assert.equal(check.signal.aborted, false, 'generation checks must survive refresh');
  assert.equal(e.images.filter(image => image.src && !image.complete).length, 1,
    'an active check leaves only one download slot across refreshes');
  check.respond(true); await flush();
  first.dispatchEvent(new Event('load')); await flush();
  assert.equal(first.hidden, false);
  e.elements.nextPage.onclick(); await flush();
  assert.ok(e.images.slice(1).every(image => !image.src), 'navigation must still cancel unfinished downloads');
  e.window.dispatchEvent(new Event('pagehide'));
});

test('a ready thumbnail retries a transient download failure until it loads', async () => {
  const e = explorer(undefined, {items:[{name:'First', kind:'image', url:'/image', size:10, thumb_url:'/thumbnail/first', ready_url:'/ready/first'}]});
  await flush(); e.intersect();
  e.images[0].dispatchEvent(new Event('error')); await flush();
  e.checks[0].respond(true); await flush();
  e.images[0].dispatchEvent(new Event('error')); await flush();
  await e.advance(1500);
  assert.equal(e.checks.length, 2, 'a failed download must retry even when generation is complete');
  e.checks[1].respond(true); await flush();
  e.images[0].dispatchEvent(new Event('load')); await flush();
  assert.equal(e.images[0].hidden, false);
  assert.equal(e.timers.size, 0);
});

test('stalled image downloads and readiness checks release thumbnail slots', async () => {
  const e = explorer();
  await flush(); e.intersect();
  await e.advance(10000);
  assert.ok(e.images.slice(0, 2).every(image => !image.src), 'timed out downloads must be cancelled');
  assert.equal(e.checks.length, 2);
  await e.advance(10000);
  assert.ok(e.checks.every(check => check.signal.aborted), 'stalled readiness requests must be cancelled');
  assert.ok(e.images[2].src && e.images[3].src, 'remaining thumbnails must get a turn');
  e.elements.nextPage.onclick(); await flush();
  assert.equal(e.elements.pageLabel.textContent, 'Page 2 of 3');
  e.window.dispatchEvent(new Event('pagehide'));
  assert.equal(e.timers.size, 0, 'navigation must clear request timeouts and retries');
});

test('thumbnail retries stop at the deadline even when every request stalls', async () => {
  const e = explorer();
  await flush(); e.intersect();
  await e.advance(240000);
  const checks = e.checks.length;
  assert.ok(checks > 0);
  assert.ok(e.images.every(image => !image.src));
  assert.ok(e.checks.every(check => check.signal.aborted));
  assert.equal(e.timers.size, 0);
  await e.advance(120000);
  assert.equal(e.checks.length, checks);
});

test('thumbnails waiting behind slow downloads get their own retry budget', async () => {
  const e = explorer(undefined, {items:Array.from({length:12}, (_, i) => ({
    name:`Clip ${i}`, kind:'video', url:'/video', size:10,
    thumb_url:`/thumbnail/${i}`, ready_url:`/ready/${i}`,
  }))});
  await flush(); e.intersect();
  await e.advance(100000);
  assert.ok(e.images[10].src && e.images[11].src,
    'queue wait time must not expire thumbnails before their first download');
  e.window.dispatchEvent(new Event('pagehide'));
  assert.equal(e.timers.size, 0);
});

test('tab-cache sources render and a changed access scope replaces loaded private images', async () => {
  let current = 'alice'; const calls = [];
  const result = {thumbnail_scope:'alice'};
  const e = explorer(undefined,result,{thumbnailCache:{
    sync:next => { const changed = current !== next; current=next; return changed; },
    load:async url => { calls.push(url); return 'data:image/jpeg;base64,/9j/'; }, forget() {},
  }});
  await flush(); e.intersect(); await flush();
  const first = e.images[0]; assert.equal(first.src,'data:image/jpeg;base64,/9j/');
  first.dispatchEvent(new Event('load')); await flush();
  result.thumbnail_scope='bob';
  e.elements.nextPage.onclick(); await flush(); e.intersect(); await flush();
  assert.ok(e.images.slice(6).some(image => image.src === 'data:image/jpeg;base64,/9j/'));
  assert.ok(calls.length > 2);
});
