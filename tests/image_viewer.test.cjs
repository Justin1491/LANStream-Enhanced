const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

test('viewer preloads neighbors after load and navigates in place outside fullscreen', async () => {
  const template = fs.readFileSync(path.join(__dirname, '../templates/image_viewer.html'), 'utf8');
  const script = template.match(/<script>([\s\S]*?)<\/script>/)[1]
    .replace(/{{ url_for\('image_file'.*?}}/, '"/image-file/0/__REL__"')
    .replace(/{{ url_for\('image_navigation'.*?}}/, '"/api/image-navigation/0/__REL__"');
  const previews = [], visits = [];
  class Picture {
    dataset = {};
    style = {};
    set src(value) { this.url = value; previews.push(this); }
    get src() { return this.url; }
    decode() { this.decoded = true; return Promise.resolve(); }
    replaceWith(next) { elements.viewerImage = next; }
  }
  const original = new Picture();
  original.dataset.rel = 'ab.jpg';
  original.url = '/image-file/0/ab.jpg';
  const elements = {viewerImage:original};
  let finish;
  const pending = new Promise(resolve => { finish = resolve; });
  const links = {
    '.viewer-prev': {dataset:{rel:'a.jpg'}},
    '.viewer-next': {dataset:{rel:'b #.jpg'}, href:'/image/0/b%20%23.jpg'},
  };
  const context = vm.createContext({
    document: {
      getElementById(id) { return elements[id] ??= Object.assign(new EventTarget(), {style:{}}); },
      querySelector(selector) { return links[selector]; },
      addEventListener() {},
    },
    Image: Picture,
    history: {replaceState(_, __, url) { visits.push(url); }},
    location: {href:'/image/0/ab.jpg'},
    async fetch(url) {
      if (url === '/api/image-navigation/0/ab.jpg') {
        return {ok:true, json:async () => ({
          previous:{relpath:'a.jpg', viewer_url:'/image/0/a.jpg'},
          next:{relpath:'b #.jpg', viewer_url:'/image/0/b%20%23.jpg'},
        })};
      }
      assert.equal(url, '/api/image-navigation/0/b%20%23.jpg');
      await pending;
      return {ok:true, json:async () => ({
        filename:'b #.jpg', viewer_url:'/image/0/b%20%23.jpg', image_url:'/image-file/0/b%20%23.jpg',
        previous:{relpath:'ab.jpg', viewer_url:'/image/0/ab.jpg'},
        next:{relpath:'c.jpg', viewer_url:'/image/0/c.jpg'},
      })};
    },
  });
  vm.runInContext(script, context);
  assert.deepEqual(previews, []);
  original.complete = true;
  original.naturalWidth = 100;
  original.onload();
  assert.deepEqual(previews.map(p => p.src), ['/image-file/0/a.jpg', '/image-file/0/b%20%23.jpg']);
  const next = previews[1];
  assert.ok(next.decoded);
  next.complete = true;
  next.naturalWidth = 100;
  const moving = context.move(1);
  // The visible node, title and URL must change before the API responds.
  assert.equal(elements.viewerImage, next);
  assert.equal(elements.viewerTitle.textContent, 'b #.jpg');
  assert.equal(elements.viewerStatus.hidden, true);
  assert.equal(context.location.href, '/image/0/ab.jpg');
  assert.deepEqual(visits, ['/image/0/b%20%23.jpg']);
  await context.move(-1);
  finish();
  await moving;
  assert.equal(elements.viewerImage, original);
  assert.equal(previews.filter(p => p.src === original.src).length, 0);
  assert.deepEqual(visits, ['/image/0/b%20%23.jpg', '/image/0/ab.jpg']);
});
