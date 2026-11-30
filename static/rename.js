(() => {
  'use strict';
  const $ = id => document.getElementById(id), dialog = $('renameDialog');
  if (!dialog) return;
  let current, key, afterRename, lastFocus, controller, saving = false;
  let originalStem, draft, baseline, savedDetails;
  const fields = $('fileEditorFields');
  const pending = new Map();
  const csrf = document.querySelector('meta[name="lanstream-csrf"]').content;
  window.LANStreamRename = (item, done) => {
    if (saving || dialog.open) return;
    current = item; afterRename = done; lastFocus = document.activeElement;
    key = item.root_id ? JSON.stringify([item.root_id, item.rel]) : item.selection_token;
    const dot = item.name.lastIndexOf('.'), extension = dot > 0 ? item.name.slice(dot) : '';
    const edit = !!item.details_url;
    draft = baseline = savedDetails = null;
    originalStem = extension ? item.name.slice(0, dot) : item.name;
    if (fields) {
      $('renameTitle').textContent = edit ? 'Edit file' : 'Rename file';
      $('renameHint').textContent = edit && !item.selection_token
        ? 'Filename editing is unavailable.' : 'The extension stays the same. Existing files are never overwritten.';
      fields.hidden = true;
      fields.disabled = false;
    }
    $('renameCurrent').textContent = item.name;
    $('renameName').value = originalStem;
    $('renameExtension').textContent = extension;
    const operation = pending.get(key);
    if (operation) $('renameName').value = operation.data.items[0].name;
    $('renameName').disabled = !!operation || (edit && !item.selection_token);
    $('renameSave').disabled = edit && !operation;
    $('renameSave').textContent = operation ? 'Check rename' : edit ? 'Save changes' : 'Save name';
    $('renameCancel').textContent = operation ? 'Close' : 'Cancel';
    $('renameStatus').textContent = operation?.result ? 'Renamed. Check rename to refresh the results.'
      : operation ? 'The rename may still be running on the server. Check rename to retry safely.' : '';
    dialog.showModal();
    if (operation) $('renameSave').focus();
    else if (edit) loadEditor(item);
    else { $('renameName').focus(); $('renameName').select(); }
  };
  async function untilAborted(signal, task) {
    if (signal.aborted) throw signal.reason;
    let aborted;
    const stopped = new Promise((_, reject) => {
      aborted = () => reject(signal.reason);
      signal.addEventListener('abort', aborted, {once:true});
    });
    try {
      return await Promise.race([stopped, task()]);
    } finally { signal.removeEventListener('abort', aborted); }
  }
  function getJson(url, data, signal, fallback) {
    return untilAborted(signal, async () => {
      const options = data
        ? {method:'POST', headers:{'Content-Type':'application/json','X-LANStream-CSRF':csrf}, body:JSON.stringify(data)}
        : {cache:'no-store'};
      const response = await fetch(url, {...options, signal});
      const result = await response.json().catch(() => ({}));
      if (!response.ok) {
        throw Object.assign(Error(result.error || fallback),
          {status: response.status});
      }
      return result;
    });
  }
  async function request(url, data, signal) {
    const result = await getJson(url, data, signal, 'Rename unavailable. Close and refresh to check the file.');
    if (result.state !== 'complete' && !result.job_id) throw Error('Rename status unavailable. Check rename to retry safely.');
    return result;
  }

  function suggestionList() {
    const list = $('fileTagSuggestions');
    if (!list) return;
    getJson('/api/tags', null, AbortSignal.timeout(10000), '').then(result => {
      list.replaceChildren(...result.tags.map(tag => {
        const option = document.createElement('option'); option.value = tag; return option;
      }));
    }).catch(() => {});
  }
  function chips(container, names, remove) {
    container.replaceChildren(...names.map(name => {
      const chip = document.createElement('span'); chip.className = 'file-chip'; chip.textContent = name;
      const button = document.createElement('button'); button.type = 'button'; button.textContent = '×';
      button.setAttribute('aria-label', 'Remove ' + name);
      button.onclick = () => remove(name);
      chip.append(button);
      return chip;
    }));
  }
  function renderDraft() {
    chips($('fileEditorTags'), draft.tags, name => {
      draft.tags = draft.tags.filter(tag => tag !== name); renderDraft(); $('fileEditorTag').focus();
    });
    if (draft.metadata) chips($('fileEditorPerformers'), draft.metadata.performers, name => {
      draft.metadata.performers = draft.metadata.performers.filter(person => person !== name);
      renderDraft(); $('fileEditorPerformer').focus();
    });
  }
  function addDraft(input, values) {
    const value = input.value.trim();
    if (value && !values.some(name => name.toLowerCase() === value.toLowerCase())) values.push(value);
    input.value = '';
  }
  async function loadEditor(item, statusAfterLoad = '') {
    $('renameStatus').textContent = 'Loading file details…';
    suggestionList();
    const reading = controller = new AbortController();
    const timer = setTimeout(() => reading.abort(), 15000);
    try {
      const result = await getJson(item.details_url, null, reading.signal, 'File details unavailable.');
      if (!dialog.open || controller !== reading) return;
      baseline = result;
      draft = {tags:[...result.tags], metadata:result.metadata && {...result.metadata, performers:[...result.metadata.performers]}};
      $('fileEditorMetadata').hidden = !draft.metadata;
      $('fileEditorTag').value = $('fileEditorPerformer').value = '';
      $('fileEditorTitle').value = draft.metadata?.title ?? '';
      $('fileEditorStudio').value = draft.metadata?.studio ?? '';
      renderDraft();
      fields.hidden = false;
      $('renameSave').disabled = false;
      $('renameStatus').textContent = statusAfterLoad;
      $(statusAfterLoad ? 'renameName' : 'renameTitle').focus();
    } catch (error) {
      if (dialog.open && controller === reading) $('renameStatus').textContent = reading.signal.aborted
        ? 'File details unavailable. Close and reopen the editor to try again.'
        : error.message || 'File details unavailable.';
    } finally {
      clearTimeout(timer);
      if (controller === reading) controller = null;
    }
  }
  async function saveDetails(signal) {
    addDraft($('fileEditorTag'), draft.tags);
    if (draft.metadata) {
      addDraft($('fileEditorPerformer'), draft.metadata.performers);
      draft.metadata.title = $('fileEditorTitle').value.trim();
      draft.metadata.studio = $('fileEditorStudio').value.trim();
    }
    renderDraft();
    const data = {version:baseline.version, revision:baseline.revision};
    if (JSON.stringify(draft.tags) !== JSON.stringify(baseline.tags)) data.tags = draft.tags;
    if (draft.metadata && ['title','studio','performers'].some(field =>
      JSON.stringify(draft.metadata[field]) !== JSON.stringify(baseline.metadata[field]))) data.metadata = draft.metadata;
    if (!('tags' in data || 'metadata' in data)) return;
    $('renameStatus').textContent = 'Saving file details…';
    savedDetails = baseline = await getJson(current.details_url, data, signal, 'Could not save file details. Check the values and try again.');
    draft = {tags:[...baseline.tags], metadata:baseline.metadata && {...baseline.metadata, performers:[...baseline.metadata.performers]}};
    renderDraft();
    suggestionList();
  }
  if (fields) {
    for (const [input, control, getValues] of [
      ['fileEditorTag', 'fileEditorAddTag', () => draft.tags],
      ['fileEditorPerformer', 'fileEditorAddPerformer', () => draft.metadata.performers],
    ]) {
      const add = () => { addDraft($(input), getValues()); renderDraft(); $(input).focus(); };
      $(control).onclick = add;
      $(input).onkeydown = event => {
        if (event.key === 'Enter' && !event.isComposing) { event.preventDefault(); add(); }
      };
    }
  }
  function operationId() {
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    bytes[6] = (bytes[6] & 15) | 64; bytes[8] = (bytes[8] & 63) | 128;
    const hex = [...bytes].map(byte => byte.toString(16).padStart(2, '0')).join('');
    return [hex.slice(0,8),hex.slice(8,12),hex.slice(12,16),hex.slice(16,20),hex.slice(20)].join('-');
  }
  $('renameCancel').onclick = () => { controller?.abort(); dialog.close(); };
  dialog.addEventListener('cancel', () => controller?.abort());
  dialog.addEventListener('close', () => {
    if (lastFocus?.isConnected) lastFocus.focus();
    if (afterRename && savedDetails) {
      const callback = afterRename, result = savedDetails;
      savedDetails = null;
      Promise.resolve().then(() => callback(null, result)).catch(() => {});
    }
  });
  $('renameForm').onsubmit = async event => {
    event.preventDefault();
    if (saving || $('renameSave').disabled) return;
    const edit = !!current.details_url;
    const name = $('renameName').value;
    const rename = !edit || (current.selection_token && name !== originalStem);
    if (edit && rename && (!name.trim() || /[\\/:*?"<>|\u0000-\u001f]/.test(name) || /[ .]$/.test(name))) {
      $('renameStatus').textContent = 'Enter a valid filename.';
      $('renameName').focus();
      return;
    }
    saving = true; $('renameSave').disabled = $('renameName').disabled = true;
    if (fields) fields.disabled = true;
    if (edit) $('renameCancel').textContent = 'Close';
    const attempt = controller = new AbortController();
    const signal = attempt.signal, deadline = setTimeout(() => attempt.abort(), 30000);
    let operation = pending.get(key);
    const fresh = !operation;
    try {
      if (edit && fresh) await saveDetails(signal);
      if (!rename && !operation) {
        if (afterRename && savedDetails) await untilAborted(signal, () => afterRename(null, savedDetails));
        savedDetails = null;
        dialog.close();
        return;
      }
      if (fresh) {
        operation = {data:{action:'rename', items:[{selection_token:current.selection_token, name}], operation_id:operationId()}};
        pending.set(key, operation);
      }
      $('renameCancel').textContent = 'Close';
      $('renameStatus').textContent = 'Renaming… Closing this dialog does not stop the server operation.';
      if (!operation.result) {
        let job = operation.job_id
          ? await request('/api/cleanup/jobs/' + encodeURIComponent(operation.job_id), null, signal)
          : await request('/api/cleanup/actions', operation.data, signal);
        operation.job_id = job.job_id;
        while (job.state !== 'complete') {
          await new Promise(resolve => setTimeout(resolve, 250));
          job = await request('/api/cleanup/jobs/' + encodeURIComponent(operation.job_id), null, signal);
        }
        const result = job.results?.[0];
        if (!result) throw Error('Rename status unavailable. Check rename to retry safely.');
        if (result.status !== 'renamed') { pending.delete(key); throw Error(result.error || 'Rename failed. Refresh and try again.'); }
        operation.result = result;
      }
      if (afterRename) {
        $('renameStatus').textContent = 'Renamed. Refreshing results…';
        await untilAborted(signal, () => afterRename(operation.result, savedDetails));
        savedDetails = null;
        dialog.close();
      } else {
        const url = new URL(location.href);
        url.pathname = url.pathname.slice(0, url.pathname.lastIndexOf('/') + 1) + encodeURIComponent(operation.result.name);
        location.assign(url.href);
      }
      pending.delete(key);
    } catch (error) {
      if (fresh && !operation?.job_id && [400, 401, 403].includes(error?.status)) pending.delete(key);
      const message = operation?.result ? 'Renamed. Refresh the page to see the new name.'
        : signal.aborted ? operation ? 'The rename may still be running on the server. Check rename to retry safely, or close and refresh.'
          : 'Could not confirm the save. Reopen Edit file to check the current details.'
        : error.message;
      $('renameStatus').textContent = savedDetails ? 'File details saved. ' + message : message;
    }
    finally {
      clearTimeout(deadline); controller = null; saving = false;
      $('renameSave').disabled = $('renameCancel').disabled = false;
      $('renameName').disabled = pending.has(key) || (edit && !current.selection_token);
      if (fields) fields.disabled = pending.has(key);
      $('renameSave').textContent = pending.has(key) ? 'Check rename' : edit ? 'Save changes' : 'Save name';
      $('renameCancel').textContent = pending.has(key) ? 'Close' : 'Cancel';
      if (dialog.open && edit && !draft && !pending.has(key)) {
        $('renameSave').disabled = true;
        loadEditor(current, $('renameStatus').textContent);
      }
    }
  };
  const inline = $('inlineTags');
  if (inline) {
    let tags = JSON.parse(inline.dataset.tags), revision = inline.dataset.revision, writing = false;
    const form = $('detailTagForm'), input = $('detailTagInput'), status = $('detailTagStatus'), tagChips = $('detailTagChips');
    const draw = () => chips(tagChips, tags, name => saveTag(name, false));
    async function saveTag(name, enabled) {
      if (writing || !name.trim()) return;
      writing = true;
      const controls = [input, ...form.querySelectorAll('button'), ...tagChips.querySelectorAll('button')];
      controls.forEach(control => { control.disabled = true; });
      status.textContent = 'Saving…';
      try {
        const result = await getJson(inline.dataset.url, {tag:name, enabled, revision},
          AbortSignal.timeout(15000), 'Could not save the tag.');
        tags = result.tags;
        revision = result.revision;
        if (enabled) input.value = '';
        draw();
        status.textContent = 'Tags saved.';
        suggestionList();
      } catch (error) { status.textContent = error.message || 'Could not confirm the save.'; }
      finally {
        writing = false;
        controls.forEach(control => { control.disabled = false; });
        input.focus();
      }
    }
    form.onsubmit = event => { event.preventDefault(); saveTag(input.value, true); };
    input.addEventListener('focus', suggestionList, {once:true});
    draw();
    document.querySelectorAll('[data-rename-file]').forEach(button => {
      button.onclick = () => {
        if (writing) return;
        const {name, token, detailsUrl, rootIndex, rel} = button.dataset;
        window.LANStreamRename({name, selection_token:token, details_url:detailsUrl, root_id:rootIndex, rel}, (renamed, result) => {
          if (renamed) {
            const url = new URL(location.href);
            url.pathname = url.pathname.slice(0, url.pathname.lastIndexOf('/') + 1) + encodeURIComponent(renamed.name);
            location.assign(url.href);
          } else if (result) {
            tags = result.tags;
            revision = result.revision;
            draw();
            $('detailTitle').textContent = result.metadata.title || name;
            $('detailFilename').hidden = !result.metadata.title;
            $('detailPerformers').textContent = result.metadata.performers.join(', ') || '—';
            $('detailStudio').textContent = result.metadata.studio || '—';
            document.title = (result.metadata.title || name) + ' · LANStream';
            status.textContent = 'File details saved.';
          }
        });
      };
    });
  }
})();
