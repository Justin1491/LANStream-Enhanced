(() => {
  'use strict';
  const explorer = document.getElementById('explorer');
  if (!explorer) return;
  const items = document.getElementById('explorerItems'), status = document.getElementById('explorerStatus');
  const query = document.getElementById('explorerQuery'), sort = document.getElementById('explorerSort');
  const fileType = document.getElementById('fileType');
  const tagFilter = document.getElementById('explorerTag'), searchField = document.getElementById('explorerSearchField');
  const scope = document.getElementById('searchScope'), direction = document.getElementById('sortDirection');
  const density = document.getElementById('gridDensity'), previous = document.getElementById('previousPage'), next = document.getElementById('nextPage');
  const csrf = document.querySelector('meta[name="lanstream-csrf"]').content;
  const tools = document.getElementById('explorerTools');
  if (tools) {
    const mobile = matchMedia('(max-width:700px)');
    const toolsLayout = () => { tools.open = !mobile.matches; };
    toolsLayout(); mobile.addEventListener('change', toolsLayout);
  }
  let controller, polling, debounce, sequence = 0, observer, stopped = false, state = {};
  let tagCatalog = [], tagCatalogError = false;
  let thumbnailImages = new Map(), thumbnailWork, viewMode;
  function resetThumbnails() {
    if (thumbnailWork) thumbnailWork.controller.abort();
    thumbnailWork = {controller: new AbortController(), queue: [], active: 0, started: new WeakSet()};
    thumbnailImages = new Map([...thumbnailImages].filter(([, image]) => image.complete && image.naturalWidth));
  }
  const jumps = document.querySelectorAll('.page-jump');
  // Browser history tracks individual visits. Up and Back to folder create new visits.
  history.scrollRestoration = 'manual';
  const folderKey = document.querySelector('meta[name="lanstream-thumbnail-scope"]').content + location.pathname;
  function folderPositions() {
    try { return JSON.parse(sessionStorage.getItem('lanstream-folders')) || {}; }
    catch (_) { return {}; }
  }
  if (location.hash === '#resume-folder' && !location.search) {
    const saved = folderPositions()[folderKey];
    history.replaceState({scrollY: saved?.y || 0}, '', location.pathname + (saved?.search || ''));
  }
  let pendingScroll;
  function rememberScroll() {
    if (pendingScroll == null && !stopped) history.replaceState({scrollY: window.scrollY}, '');
  }
  window.addEventListener('scrollend', rememberScroll);
  window.addEventListener('pagehide', () => {
    if (explorer.dataset.mode !== 'browse') return;
    const folders = folderPositions();
    delete folders[folderKey];
    folders[folderKey] = {search: location.search, y: pendingScroll ?? window.scrollY};
    const recent = Object.fromEntries(Object.entries(folders).slice(-50));
    try { sessionStorage.setItem('lanstream-folders', JSON.stringify(recent)); }
    catch (_) { /* Storage may be disabled. */ }
  });
  function restore() {
    clearTimeout(debounce);
    pendingScroll = history.state?.scrollY ?? 0;
    const params = new URLSearchParams(location.search);
    state = {page: Number(params.get('page')) || 1, q: params.get('q') || '', sort: params.get('sort') || 'name', direction: params.get('direction') || 'asc', scope: params.get('scope') || 'all', root: params.get('root') || explorer.dataset.root || '0', relative: params.get('relative') || explorer.dataset.relative, file_type: params.get('file_type') || 'all'};
    if (tagFilter) {
      state.tag = params.get('tag') || '';
      showTagFilter();
    }
    fileType.value = state.file_type;
    if (!fileType.value) fileType.value = state.file_type = 'all';
    if (query) query.value = state.q;
    if (searchField) {
      searchField.value = params.get('field') || (params.has('q') ? 'filename' : 'all');
      if (!searchField.value) searchField.value = 'all';
      state.field = searchField.value;
    }
    if (sort) sort.value = state.sort;
    if (scope) scope.value = state.scope;
    if (direction) direction.textContent = state.direction === 'desc' ? 'Descending' : 'Ascending';
  }
  function preference(key, fallback) { try { return localStorage.getItem(key) || fallback; } catch (_) { return fallback; } }
  function save(key, value) { try { localStorage.setItem(key, value); } catch (_) {} }
  function view(mode) {
    if (!['list', 'grid', 'details'].includes(mode)) mode = 'list';
    const reloadDetails = viewMode && viewMode !== mode && mode === 'details';
    viewMode = mode;
    items.className = 'explorer-items ' + mode;
    document.querySelectorAll('[data-view]').forEach(button => button.setAttribute('aria-pressed', button.dataset.view === mode));
    document.querySelector('.details-heading').classList.toggle('visible', mode === 'details');
    document.getElementById('densityControl').hidden = mode !== 'grid'; save('lanstream-view', mode);
    if (reloadDetails && explorer.dataset.mode !== 'favorites') load(false);
  }
  document.querySelectorAll('[data-view]').forEach(button => button.onclick = () => view(button.dataset.view));
  density.value = preference('lanstream-density', '180');
  function gridSize() { items.style.setProperty('--grid-size', density.value + 'px'); save('lanstream-density', density.value); }
  density.oninput = gridSize; gridSize();
  view(preference('lanstream-view', matchMedia('(max-width:700px)').matches ? 'list' : 'grid'));
  function element(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }
  function size(bytes) {
    if (bytes === null || bytes === undefined) return '—';
    if (bytes < 1024) return bytes + ' B';
    const unit = Math.min(3, Math.floor(Math.log(bytes) / Math.log(1024)));
    return (bytes / 1024 ** unit).toFixed(1) + ' ' + ['B', 'KB', 'MB', 'GB'][unit];
  }
  function duration(seconds) {
    if (seconds === null || seconds === undefined || !Number.isFinite(seconds)) return '—';
    const total = Math.floor(seconds);
    return [Math.floor(total / 3600), Math.floor(total / 60) % 60, total % 60].map(value => String(value).padStart(2, '0')).join(':');
  }
  async function write(url, data) {
    const response = await fetch(url, {method: 'POST', headers: {'Content-Type': 'application/json', 'X-LANStream-CSRF': csrf}, body: JSON.stringify(data)});
    if (!response.ok) {
      const result = await response.json().catch(() => ({}));
      throw Error(result.error || (response.status === 401 ? 'Sign in again to continue.' : 'Action failed. The item may be missing or access may have changed.'));
    }
    return response.json();
  }
  function tagOptions(names) {
    return names.map(name => {
      const option = element('option', '', name);
      option.value = name;
      return option;
    });
  }
  function showTagFilter() {
    if (!tagFilter) return;
    const all = element('option', '', tagCatalogError ? 'Tag list unavailable' : 'All tags');
    all.value = '';
    const names = state.tag && !tagCatalog.includes(state.tag) ? [state.tag, ...tagCatalog] : tagCatalog;
    tagFilter.replaceChildren();
    tagFilter.append(all, ...tagOptions(names));
    tagFilter.value = state.tag;
  }
  async function loadTagCatalog() {
    try {
      const response = await fetch('/api/tags', {cache:'no-store'});
      if (!response.ok) throw Error();
      tagCatalog = (await response.json()).tags;
      tagCatalogError = false;
    } catch (_) { tagCatalogError = true; }
    showTagFilter();
  }
  function render(result, background) {
    if (result.state !== 'loading' && state.page !== result.page) {
      resetThumbnails();
      state.page = result.page;
      history.replaceState(history.state, '', location.pathname + '?' + new URLSearchParams(state));
    }
    if (observer) observer.disconnect();
    const work = thumbnailWork, signal = work.controller.signal, thumbnails = work.queue;
    function drainThumbnails() {
      // Leave connections free for paging while slow shares serve thumbnails.
      while (!signal.aborted && work.active < 2 && thumbnails.length) {
        work.active++;
        thumbnails.shift()().finally(() => { work.active--; drainThumbnails(); });
      }
    }
    observer = new IntersectionObserver(entries => entries.forEach(entry => {
      if (!entry.isIntersecting) return;
      observer.unobserve(entry.target);
      const image = entry.target.querySelector('img'); let deadline, attempts = 0, retry;
      if (!image || work.started.has(image)) return;
      work.started.add(image);
      signal.addEventListener('abort', () => clearTimeout(retry), {once: true});
      const loadImage = () => new Promise(resolve => {
        if (stopped || signal.aborted || !image.isConnected || Date.now() >= deadline) { resolve(false); return; }
        let timeout, finished = false;
        const download = new AbortController();
        const done = event => {
          if (finished) return;
          finished = true; download.abort();
          clearTimeout(timeout);
          image.removeEventListener('load', done); image.removeEventListener('error', done);
          signal.removeEventListener('abort', cancel);
          const loaded = event?.type === 'load';
          image.hidden = !loaded;
          if (!loaded) { image.removeAttribute('src'); window.LANStreamThumbnailCache?.forget(url); }
          resolve(loaded);
        };
        const cancel = () => done();
        image.addEventListener('load', done, {once: true}); image.addEventListener('error', done, {once: true});
        signal.addEventListener('abort', cancel, {once: true});
        timeout = setTimeout(cancel, Math.min(10000, deadline - Date.now()));
        const url = image.dataset.src + '?v=' + encodeURIComponent(image.dataset.version);
        if (window.LANStreamThumbnailCache) {
          window.LANStreamThumbnailCache.load(url, download.signal).then(source => { if (!finished) image.src = source; }).catch(cancel);
        } else image.src = url;
      });
      const check = async () => {
        if (stopped || signal.aborted || !image.isConnected || Date.now() >= deadline) return;
        const requestController = new AbortController(), cancel = () => requestController.abort();
        signal.addEventListener('abort', cancel, {once: true});
        const timeout = setTimeout(cancel, Math.min(10000, deadline - Date.now()));
        try {
          const response = await fetch(image.dataset.ready, {cache: 'no-store', signal: requestController.signal});
          if (!response.ok) return;
          const ready = await response.json();
          if (signal.aborted || !image.isConnected) return;
          if (ready.ready && await loadImage()) return;
          if (ready.failed) return;
        } catch (_) { /* Revisit to retry unavailable thumbnails. */ }
        finally { clearTimeout(timeout); signal.removeEventListener('abort', cancel); }
        if (!signal.aborted && Date.now() < deadline) retry = setTimeout(() => { thumbnails.push(check); drainThumbnails(); }, Math.min(1500, 250 * 2 ** Math.floor(++attempts / 4)));
      };
      // Cached images need one request; only missing images need generation polling.
      thumbnails.push(async () => { deadline = Date.now() + 90000; if (!await loadImage()) await check(); }); drainThumbnails();
    }), {rootMargin: '160px 0px'});
    const fragment = document.createDocumentFragment(), nextImages = new Map();
    for (const item of result.items) {
      const row = element('article', 'explorer-item'), link = element('a', 'item-main'); link.href = item.url; link.onclick = rememberScroll;
      const preview = element('span', 'item-preview', item.kind.toUpperCase());
      if (item.kind === 'folder') { preview.textContent = ''; preview.append(element('span', 'folder-icon')); }
      if (item.thumb_url) {
        const key = JSON.stringify([item.thumb_url, item.mtime, item.size]);
        let image = thumbnailImages.get(key);
        if (!image) {
          image = element('img'); image.alt = ''; image.hidden = true;
          image.dataset.src = item.thumb_url; image.dataset.ready = item.ready_url;
          image.dataset.version = JSON.stringify([item.root_id, item.mtime, item.size]);
        }
        if (!image.complete || !image.naturalWidth) observer.observe(preview);
        preview.append(image); nextImages.set(key, image);
      }
      const label = element('div', 'item-label'); label.append(element('span', 'item-name', item.name));
      if (explorer.dataset.mode !== 'browse') label.append(element('span', 'item-location', item.location));
      if (item.tags?.length) label.append(element('span', 'item-tags', item.tags.join(' · ')));
      if (item.metadata) {
        const {title, performers, studio} = item.metadata;
        const details = element('div', 'item-annotations');
        for (const [field, name, value] of [['title', 'Title', title], ['performer', 'Performers', performers?.join(', ')], ['studio', 'Studio', studio]]) {
          if (!value || (explorer.dataset.mode === 'browse' && state.sort !== field)) continue;
          const detail = element('span');
          detail.append(element('strong', '', name + ' '), element('span', '', value));
          details.append(detail);
        }
        if (details.children.length) label.append(details);
      }
      const modified = item.mtime == null ? '—' : new Date(item.mtime * 1000).toLocaleString();
      if (explorer.dataset.mode === 'favorites' && item.kind === 'video') {
        const metadata = element('dl', 'item-favorite-meta');
        for (const [name, value] of [['Size', size(item.size)], ['Duration', duration(item.duration)], ['Modified', modified]]) metadata.append(element('dt', '', name), element('dd', '', value));
        label.append(metadata);
      }
      link.append(preview, label, element('span', 'item-size', item.kind === 'folder' ? '—' : size(item.size)), element('span', 'item-duration', item.kind === 'video' ? duration(item.duration) : '—'), element('span', 'item-date', modified), element('span', 'item-kind', item.kind));
      row.append(link); const actions = element('div', 'item-actions');
      if (['folder', 'video'].includes(item.kind)) {
        const favorite = element('button', 'favorite-button', item.favorite ? '★' : '☆'); favorite.type = 'button'; favorite.setAttribute('aria-label', 'Favorite ' + item.name); favorite.setAttribute('aria-pressed', item.favorite);
        favorite.onclick = async () => {
          favorite.disabled = true;
          try { await write('/api/favorites', {root_index: item.root_index, rel: item.rel, kind: item.kind, enabled: !item.favorite}); item.favorite = !item.favorite; favorite.textContent = item.favorite ? '★' : '☆'; favorite.setAttribute('aria-pressed', item.favorite); if (explorer.dataset.mode === 'favorites' && !item.favorite) await load(false); }
          catch (error) { status.textContent = error.message; } finally { favorite.disabled = false; }
        }; actions.append(favorite);
      }
      if (item.kind !== 'folder' && item.mtime != null && item.rel) {
        const menu = element('button', 'file-menu', '⋯');
        menu.type = 'button';
        menu.setAttribute('aria-label', 'Edit file ' + item.name);
        menu.setAttribute('aria-haspopup', 'dialog');
        menu.dataset.editKey = JSON.stringify([item.root_index, item.rel]);
        const details = '/api/file-details/' + item.root_index + '/' + item.rel.split('/').map(encodeURIComponent).join('/');
        menu.onclick = () => window.LANStreamRename({...item, details_url:details}, async renamed => {
          await load(false);
          if (tagFilter) await loadTagCatalog();
          const key = JSON.stringify([item.root_index, renamed?.rel || item.rel]);
          const replacement = [...items.querySelectorAll('[data-edit-key]')].find(button => button.dataset.editKey === key);
          setTimeout(() => (replacement || query || fileType).focus(), 0);
        });
        actions.append(menu);
      }
      if (explorer.dataset.mode !== 'browse') { const folder = element('a', 'item-folder-link', 'Open folder'); folder.href = item.folder_url; actions.append(folder); }
      row.append(actions); fragment.append(row);
    }
    items.replaceChildren(fragment); thumbnailImages = nextImages;
    const missingDurations = document.getElementById('missingDurations');
    if (missingDurations) missingDurations.hidden = state.sort !== 'duration' || !result.items.some(item => item.kind === 'video' && item.duration == null);
    const scanning = result.state === 'loading';
    status.textContent = scanning ? 'Reading this folder for the first time… SMB enumeration may take a while.' : result.error ? result.error + (result.version ? ' Showing the last cached snapshot.' : '') : result.state === 'stale' ? result.total.toLocaleString() + ' items · cached snapshot, refreshing in the background.' : result.total ? result.total.toLocaleString() + (result.total === 1 ? ' item' : ' items') : 'No matching folders or supported files.';
    const favoritesEmpty = document.getElementById('favoritesEmpty');
    if (favoritesEmpty) {
      const empty = !scanning && !result.error && result.total === 0, filtered = state.file_type !== 'all';
      favoritesEmpty.hidden = !empty;
      document.getElementById('favoritesEmptyTitle').textContent = filtered ? 'No matching favorites' : 'No favorites yet';
      document.getElementById('favoritesEmptyDescription').textContent = filtered ? 'Choose All to see favorites of every file type.' : 'Tap the star beside a video or folder to keep it here.';
      document.getElementById('favoritesBrowse').hidden = filtered;
      document.getElementById('clearFavoriteFilter').hidden = !filtered;
      document.getElementById('explorerPagination').hidden = empty;
      if (empty) status.textContent = '';
    }
    const searchLocation = document.getElementById('searchContextLocation');
    if (searchLocation) {
      const context = result.scope_context;
      document.getElementById('searchContextLabel').textContent = context ? context.recursive ? 'Searching this folder and its subfolders' : 'Searching this folder' : 'Searching indexed libraries';
      searchLocation.textContent = context ? [context.root_label, context.relative].filter(Boolean).join(' / ') : 'All accessible indexed roots';
      document.getElementById('searchContextDetails').textContent = context ? context.recursive ? 'Subfolders included' : 'Subfolders excluded' : '';
    }
    if (result.updated_at && !scanning) status.textContent += ' · Updated ' + new Date(result.updated_at * 1000).toLocaleString();
    jumps.forEach(form => {
      form.hidden = result.pages <= 1;
      const input = form.querySelector('input');
      input.max = result.pages;
      form.querySelector('span').textContent = 'of ' + result.pages;
      if (!background || input !== document.activeElement) input.value = state.page;
    });
    previous.disabled = state.page <= 1; next.disabled = state.page >= result.pages;
    document.getElementById('pageLabel').textContent = 'Page ' + state.page + ' of ' + Math.max(1, result.pages);
    document.getElementById('coverage').textContent = result.coverage ? result.coverage.map(root => root.folders + ' cached folders / ' + root.items.toLocaleString() + ' items').join(' · ') + ' · Partial coverage until recursive indexing completes; offline results may be stale.' : '';
    if (scanning || result.refreshing) polling = setTimeout(() => load(false, true), 1500);
  }
  async function load(historyUpdate = true, background = false) {
    clearTimeout(polling); if (controller) controller.abort(); controller = new AbortController(); const current = ++sequence;
    if (!background) resetThumbnails();
    const params = new URLSearchParams(state);
    if (historyUpdate) {
      rememberScroll();
      pendingScroll = null;
      history.pushState(null, '', location.pathname + '?' + params);
    }
    if (viewMode === 'details') params.set('details', '1');
    status.textContent = 'Loading cached results…';
    const searchLocation = document.getElementById('searchContextLocation');
    if (searchLocation) { searchLocation.textContent = 'Checking search location…'; document.getElementById('searchContextDetails').textContent = ''; }
    try { const response = await fetch(explorer.dataset.api + '?' + params, {signal: controller.signal, cache: 'no-store', headers: background ? {'X-LANStream-Poll':'1'} : {}});
      if (!response.ok) throw Error(response.status === 401 ? 'Sign in again to continue.' : 'Unable to load this folder. Check access and try again.');
      const result = await response.json();
      if (current === sequence) {
        if (result.thumbnail_scope !== undefined && window.LANStreamThumbnailCache?.sync(result.thumbnail_scope)) {
          resetThumbnails(); thumbnailImages.clear();
        }
        render(result, background);
        if (pendingScroll != null && result.state !== 'loading') {
          window.scrollTo(0, pendingScroll);
          pendingScroll = null;
        }
      }
    } catch (error) { if (error.name !== 'AbortError' && current === sequence) status.textContent = error.message; }
  }
  function changed() { state.page = 1; load(); }
  if (query) query.oninput = () => { clearTimeout(debounce); state.q = query.value; debounce = setTimeout(changed, 250); };
  if (searchField) searchField.onchange = () => { clearTimeout(debounce); state.field = searchField.value; changed(); };
  if (sort) sort.onchange = () => { state.sort = sort.value; changed(); };
  if (tagFilter) {
    tagFilter.onchange = () => { state.tag = tagFilter.value; changed(); };
    loadTagCatalog();
  }
  fileType.onchange = () => { state.file_type = fileType.value; changed(); };
  const clearFavoriteFilter = document.getElementById('clearFavoriteFilter');
  if (clearFavoriteFilter) clearFavoriteFilter.onclick = () => { state.file_type = fileType.value = 'all'; changed(); };
  if (scope) scope.onchange = () => { state.scope = scope.value; changed(); };
  if (direction) direction.onclick = () => { state.direction = state.direction === 'asc' ? 'desc' : 'asc'; direction.textContent = state.direction === 'desc' ? 'Descending' : 'Ascending'; changed(); };
  function goToPage(page) {
    if (page !== state.page) {
      state.page = page;
      load();
    }
    window.scrollTo(0, 0);
  }
  previous.onclick = () => goToPage(state.page - 1);
  next.onclick = () => goToPage(state.page + 1);
  jumps.forEach(form => {
    form.onsubmit = event => {
      event.preventDefault();
      goToPage(form.querySelector('input').valueAsNumber);
    };
  });
  const refresh = document.getElementById('refreshFolder');
  if (refresh) refresh.onclick = async () => { refresh.disabled = true;
    try { await write(explorer.dataset.api.replace('/api/browse/', '/api/refresh/'), {}); await load(false); }
    catch (error) { status.textContent = error.message; } finally { refresh.disabled = false; }
  };
  let indexPoll;
  async function indexStatus(action) {
    const url = '/api/index/' + explorer.dataset.root + '?relative=' + encodeURIComponent(explorer.dataset.relative);
    try { const response = action ? await write(url, {action}) : await (await fetch(url)).json(); const crawl = response.crawls[0];
      if (stopped) return;
      document.getElementById('indexStatus').textContent = crawl ? (crawl.paused ? 'Paused' : crawl.running ? 'Indexing library' : crawl.automatic ? 'Watching for changes' : 'Complete') + ': ' + crawl.completed + ' folders read, ' + crawl.pending + ' queued, ' + crawl.errors + ' errors.' : explorer.dataset.automaticIndexing === 'true' ? 'Automatic library indexing is starting.' : 'Automatic indexing is disabled. Use Resume / refresh library index to start.';
    } catch (_) { if (!stopped) document.getElementById('indexStatus').textContent = 'Indexing status unavailable. Retrying…'; }
    if (!stopped) indexPoll = setTimeout(() => indexStatus(), 2000);
  }
  if (document.getElementById('startIndex')) {
    document.getElementById('startIndex').onclick = () => { clearTimeout(indexPoll); indexStatus('start'); };
    document.getElementById('pauseIndex').onclick = () => { clearTimeout(indexPoll); indexStatus('pause'); }; indexStatus();
  }
  let thumbnailPoll;
  const prepare = document.getElementById('prepareThumbnails'), stop = document.getElementById('stopThumbnails');
  async function preparationStatus(action) {
    clearTimeout(thumbnailPoll);
    const label = document.getElementById('thumbnailStatus');
    const url = '/api/prepare-thumbnails/' + explorer.dataset.root + '?relative=' + encodeURIComponent(explorer.dataset.relative);
    if (action) prepare.disabled = stop.disabled = true;
    try {
      let response;
      if (action) response = await write(url, {action});
      else {
        const result = await fetch(url, {cache: 'no-store'});
        if (!result.ok) throw Error('Thumbnail preparation status unavailable. Retrying…');
        response = await result.json();
      }
      if (stopped) return;
      const job = response.preparation;
      prepare.disabled = !!(job && job.running); stop.hidden = !(job && job.running); stop.disabled = !!(job && job.stopping);
      label.textContent = !job ? '' : job.error || (job.stopping ? (job.running ? 'Stopping preparation' : 'Preparation stopped') : job.running ? (job.paused ? 'Preparation paused during playback' : 'Preparing thumbnails') : 'Preparation complete') + ': ' + job.ready.toLocaleString() + ' ready, ' + job.failed.toLocaleString() + ' failed, ' + job.checked.toLocaleString() + ' checked.';
      if (job && job.running) thumbnailPoll = setTimeout(() => preparationStatus(), 1000);
    } catch (error) {
      if (stopped) return;
      label.textContent = error.message || 'Thumbnail preparation status unavailable. Retrying…';
      prepare.disabled = false; stop.disabled = false;
      thumbnailPoll = setTimeout(() => preparationStatus(), 2000);
    }
  }
  if (prepare) {
    prepare.onclick = () => preparationStatus('start'); stop.onclick = () => preparationStatus('stop'); preparationStatus();
  }
  window.addEventListener('popstate', () => { restore(); load(false); });
  window.addEventListener('pagehide', () => { stopped = true; clearTimeout(polling); clearTimeout(indexPoll); clearTimeout(thumbnailPoll); clearTimeout(debounce); if (controller) controller.abort(); if (thumbnailWork) thumbnailWork.controller.abort(); if (observer) observer.disconnect(); });
  window.addEventListener('pageshow', event => { if (event.persisted) { stopped = false; restore(); load(false); if (prepare) preparationStatus(); if (document.getElementById('startIndex')) indexStatus(); } });
  restore(); load(false);
})();
