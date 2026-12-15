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
  const elements = {}, previews = [], visits = [];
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
    Image: class { set src(url) { previews.push(url); } },
    history: {replaceState(_, __, url) { visits.push(url); }},
    location: {href:'/image/0/ab.jpg'},
    async fetch(url) {
      assert.equal(url, '/api/image-navigation/0/b%20%23.jpg');
      return {ok:true, json:async () => ({
        filename:'b #.jpg', viewer_url:'/image/0/b%20%23.jpg', image_url:'/image-file/0/b%20%23.jpg',
        previous:{relpath:'ab.jpg', viewer_url:'/image/0/ab.jpg'},
        next:{relpath:'c.jpg', viewer_url:'/image/0/c.jpg'},
      })};
    },
  });
  vm.runInContext(script, context);
  assert.deepEqual(previews, []);
  elements.viewerImage.onload();
  assert.deepEqual(previews, ['/image-file/0/a.jpg', '/image-file/0/b%20%23.jpg']);
  await context.move(1);
  assert.equal(context.location.href, '/image/0/ab.jpg');
  assert.deepEqual(visits, ['/image/0/b%20%23.jpg']);
  assert.equal(elements.viewerImage.src, '/image-file/0/b%20%23.jpg');
  elements.viewerImage.onload();
  assert.deepEqual(previews.slice(2), ['/image-file/0/ab.jpg', '/image-file/0/c.jpg']);
});
