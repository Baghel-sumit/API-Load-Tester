// loadtool UI. Plain JS, no build step, no external assets.
//
// Rules this file keeps:
// - Every /api/* call sends the X-Loadtool-Key header (value from <meta name="lt-key">).
// - Server data (collection content may come from imported Postman files) only reaches
//   the DOM as text: el()/textContent/attributes, never innerHTML.
// - Variable values are never kept in localStorage/sessionStorage or in page state; a
//   value is in the DOM only while the user types it or after they click "Show".
'use strict';

(() => {
  const KEY = document.querySelector('meta[name="lt-key"]').content;
  const METHODS = ['GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD'];
  const NO_BODY = new Set(['GET', 'HEAD']);
  const UNDER_DELIVERY_RATIO = 0.95;
  // POST /api/runs 409 body when a fresh plan targets other hosts than the dialog showed (app.py)
  const HOSTS_CHANGED = 'The target hosts changed since you confirmed — review the run again.';
  const $ = (id) => document.getElementById(id);

  const S = {
    collections: [],
    file: null,          // open collection file name
    col: null,           // GET /api/collections/{file}
    ticked: new Set(),   // API names ticked for the next run (per collection)
    form: null,          // open editor (API or collection settings)
    baseline: null,      // form snapshot when last loaded/saved
    needed: [],          // [{name, set, source}]
    neededSeq: 0,
    varRows: new Map(),
    run: null,           // last GET /api/runs/current
    pollTimer: null,
    viewing: null,       // id of the past run shown in #report
    stopRequested: null, // id of the run we asked to stop
  };

  // ---- small helpers ----------------------------------------------------------------

  function el(tag, attrs, ...kids) {
    const n = document.createElement(tag);
    let value;
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v == null || v === false) continue;
      if (k === 'class') n.className = v;
      else if (k === 'text') n.textContent = v;
      else if (k === 'value') value = v;
      else if (k.startsWith('on')) n.addEventListener(k.slice(2), v);
      else if (typeof v === 'boolean') n[k] = v;
      else n.setAttribute(k, String(v));
    }
    for (const kid of kids.flat(Infinity)) {
      if (kid == null || kid === false) continue;
      n.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
    }
    if (value !== undefined) n.value = value;
    return n;
  }

  const isObj = (v) => v !== null && typeof v === 'object' && !Array.isArray(v);

  // Exact numbers in API bodies: a JS number can't reproduce every JSON number text
  // (100.0 prints as 100; integers above 2^53 get rounded), and editing an unrelated
  // field must not change the request payload. Where the browser supports it, such
  // numbers are kept as JSON.rawJSON(source), which JSON.stringify writes back verbatim.
  const HAS_RAW_JSON = typeof JSON.rawJSON === 'function' && typeof JSON.isRawJSON === 'function';
  const isRaw = (v) => HAS_RAW_JSON && JSON.isRawJSON(v);
  function exactNumbers(key, value, ctx) {
    if (HAS_RAW_JSON && typeof value === 'number' && ctx && typeof ctx.source === 'string'
        && ctx.source !== String(value)) {
      return JSON.rawJSON(ctx.source);
    }
    return value;
  }
  // rawJSON -> plain number everywhere (for fields the page reads as numbers).
  function plainNumbers(v) {
    if (isRaw(v)) return Number(v.rawJSON);
    if (Array.isArray(v)) return v.map(plainNumbers);
    if (v !== null && typeof v === 'object') {
      const o = {};
      for (const [k, x] of Object.entries(v)) o[k] = plainNumbers(x);
      return o;
    }
    return v;
  }
  // A collection read with exact numbers kept only inside each API's body.
  function exactBodies(data) {
    const bodies = (data.apis || []).map((a) => (a && a.raw && typeof a.raw === 'object' && 'body' in a.raw ? a.raw.body : undefined));
    const out = plainNumbers(data);
    (out.apis || []).forEach((a, i) => { if (bodies[i] !== undefined) a.raw.body = bodies[i]; });
    return out;
  }
  const copy = (v) => (v === undefined ? undefined : JSON.parse(JSON.stringify(v), exactNumbers));
  const plural = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`;

  async function api(method, path, body, { exact = false } = {}) {
    const opts = { method, headers: { 'X-Loadtool-Key': KEY } };
    if (body !== undefined) {
      opts.headers['Content-Type'] = 'application/json';
      opts.body = JSON.stringify(body);
    }
    let res;
    try {
      res = await fetch(path, opts);
    } catch (e) {
      return { ok: false, status: 0, data: { error: 'cannot reach the loadtool server (is it still running?)' } };
    }
    let data = null;
    if (res.status !== 204) {
      try {
        data = exact ? JSON.parse(await res.text(), exactNumbers) : await res.json();
      } catch (e) { data = { error: `HTTP ${res.status}` }; }
    }
    return { ok: res.ok, status: res.status, data };
  }

  const errText = (r) => (r.data && typeof r.data.error === 'string' ? r.data.error : `request failed (HTTP ${r.status})`);
  const colPath = (suffix = '') => `/api/collections/${encodeURIComponent(S.file)}${suffix}`;

  let toastTimer = null;
  function toast(msg, isError = false) {
    const t = $('toast');
    t.textContent = msg;
    t.className = 'toast' + (isError ? ' error' : '');
    t.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { t.hidden = true; }, isError ? 6000 : 2500);
  }

  function readJsonFile(file) {
    return new Promise((resolve, reject) => {
      const fr = new FileReader();
      fr.onload = () => {
        try { resolve(JSON.parse(fr.result)); } catch (e) { reject(new Error(`${file.name} is not valid JSON`)); }
      };
      fr.onerror = () => reject(new Error(`could not read ${file.name}`));
      fr.readAsText(file);
    });
  }

  function fmtSecs(s) {
    if (s == null) return '-';
    s = Math.round(s);
    const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
    if (h) return `${h}h ${m}m${sec ? ` ${sec}s` : ''}`;
    if (m) return `${m}m${sec ? ` ${sec}s` : ''}`;
    return `${sec}s`;
  }
  const fmtInt = (n) => (n == null ? '-' : Number(n).toLocaleString('en-US'));
  const fmtMs = (v) => (v == null ? '-' : String(Math.round(v)));
  const fmtPct = (v, digits = 2) => (v == null ? '-' : `${(v * 100).toFixed(digits)}%`);
  const fmtCounts = (d) => {
    const parts = Object.entries(d || {}).map(([k, v]) => `${k} ×${fmtInt(v)}`);
    return parts.length ? parts.join(' · ') : '-';
  };
  const fmtTime = (iso) => (iso ? String(iso).replace('T', ' ') : '');

  // ---- modal ------------------------------------------------------------------------

  // buttons: [{label, value, kind, disabled, action}] — `action` (async) runs first and
  // keeps the dialog open when it returns false. Escape resolves null.
  function modal(title, content, buttons, { wide = false } = {}) {
    const dlg = el('dialog', { class: 'modal' + (wide ? ' wide' : '') });
    let resolve;
    const done = new Promise((r) => { resolve = r; });
    const btns = {};
    const finish = (v) => {
      if (!dlg.open) return;
      dlg.close();
      dlg.remove();
      resolve(v);
    };
    const foot = el('div', { class: 'modal-foot' });
    for (const b of buttons) {
      const be = el('button', {
        class: b.kind || '', text: b.label, disabled: !!b.disabled,
        onclick: async () => {
          if (b.action) {
            be.disabled = true;
            let ok = false;
            try { ok = await b.action(); } finally { be.disabled = false; }
            if (!ok) return;
          }
          finish(b.value);
        },
      });
      btns[b.value] = be;
      foot.append(be);
    }
    dlg.addEventListener('cancel', (e) => { e.preventDefault(); finish(null); });
    dlg.append(el('h3', { text: title }), el('div', { class: 'modal-body' }, content), foot);
    document.body.append(dlg);
    dlg.showModal();
    return { done, btns, finish };
  }

  const ask = (title, message, buttons) => modal(title, el('div', {}, message), buttons).done;

  // ---- dirty tracking & guards --------------------------------------------------------

  const isDirty = () => !!S.form && S.form.snapshot() !== S.baseline;

  function markChanged() {
    const dirty = isDirty();
    if (S.form && S.form.dirtyEl) S.form.dirtyEl.hidden = !dirty;
    updateRunButton();
  }

  async function guardUnsaved() {
    if (!isDirty()) return true;
    const what = S.form.kind === 'defaults' ? 'the collection settings' : `API '${S.form.title()}'`;
    const choice = await ask('Unsaved changes', `You have unsaved changes to ${what}.`, [
      { label: 'Cancel', value: 'cancel' },
      { label: 'Discard', value: 'discard', kind: 'danger' },
      { label: 'Save', value: 'save', kind: 'primary' },
    ]);
    if (choice === 'save') return saveEditor();
    if (choice === 'discard') {
      setForm(null);
      return true;
    }
    return false;
  }

  window.addEventListener('beforeunload', (e) => {
    if (isDirty()) { e.preventDefault(); e.returnValue = ''; }
  });

  // ---- collections ------------------------------------------------------------------

  async function loadCollections(select) {
    const r = await api('GET', '/api/collections');
    if (!r.ok) { toast(errText(r), true); return; }
    S.collections = r.data;
    const files = S.collections.map((c) => c.file);
    let target = select && files.includes(select) ? select : S.file;
    if (!files.includes(target)) {
      const pidge = files.find((f) => /^pidge-backend\./.test(f));
      target = pidge || files[0] || null;
    }
    await openCollection(target);
  }

  async function refreshCollectionList() {
    const r = await api('GET', '/api/collections');
    if (r.ok) { S.collections = r.data; renderCollectionSelect(); }
  }

  function renderCollectionSelect() {
    const sel = $('collection');
    sel.replaceChildren();
    if (!S.collections.length) sel.append(el('option', { value: '', text: '(no collections yet)', disabled: true }));
    for (const c of S.collections) sel.append(el('option', { value: c.file, text: c.file }));
    sel.append(el('option', { value: '__new__', text: 'New collection…' }));
    sel.value = S.file || '';
  }

  async function openCollection(file) {
    S.file = file;
    S.col = null;
    S.ticked = new Set();
    S.form = null;
    S.baseline = null;
    $('env-status').textContent = '';
    renderCollectionSelect();
    await reloadCollection();
    renderEditor();
  }

  // Re-read the open collection (list, version, per-API errors). Leaves the editor alone.
  async function reloadCollection() {
    if (!S.file) {
      S.col = null;
    } else {
      const r = await api('GET', colPath(), undefined, { exact: true });
      if (!r.ok) {
        S.col = null;
        toast(errText(r), true);
      } else {
        S.col = exactBodies(r.data);
      }
    }
    const valid = new Set(validApis().map((a) => a.raw.name));
    for (const n of [...S.ticked]) if (!valid.has(n)) S.ticked.delete(n);
    const disabled = !S.col || !!S.col.file_error;
    for (const id of ['add-api', 'import-curl', 'load-env', 'open-settings', 'select-all', 'select-none']) $(id).disabled = disabled;
    renderApiList();
    await refreshNeeded();
  }

  const validApis = () => (S.col && !S.col.file_error ? S.col.apis.filter((a) => !a.error && isObj(a.raw)) : []);
  const apiName = (a) => (isObj(a.raw) && typeof a.raw.name === 'string' && a.raw.name ? a.raw.name : `(unnamed #${a.index + 1})`);

  async function newCollection() {
    const input = el('input', { type: 'text', placeholder: 'e.g. orders-service', autocomplete: 'off' });
    const err = el('div', { class: 'error-box', hidden: true });
    let created = null;
    const m = modal('New collection', [
      el('div', { class: 'help', text: 'Creates an empty collection file in the collections folder.' }),
      input, err,
    ], [
      { label: 'Cancel', value: null },
      {
        label: 'Create', value: 'ok', kind: 'primary',
        action: async () => {
          const r = await api('POST', '/api/collections', { name: input.value });
          if (!r.ok) { err.textContent = errText(r); err.hidden = false; return false; }
          created = r.data.file;
          return true;
        },
      },
    ]);
    input.addEventListener('keydown', (e) => { if (e.key === 'Enter') m.btns.ok.click(); });
    input.focus();
    if ((await m.done) === 'ok' && created) await loadCollections(created);
  }

  // ---- API list -----------------------------------------------------------------------

  function renderApiList() {
    const list = $('api-list');
    list.replaceChildren();
    if (!S.col) {
      list.append(el('div', { class: 'muted small', text: S.file ? 'Could not load this collection.' : 'No collection open.' }));
      updateRunButton();
      return;
    }
    if (S.col.file_error) {
      list.append(el('div', { class: 'error-box' }, `This file can't be read: ${S.col.file_error}`));
    } else if (!S.col.apis.length) {
      list.append(el('div', { class: 'muted small', text: 'No APIs yet. Use + API or Import Postman.' }));
    }
    const openIndex = S.form && S.form.kind === 'api' ? S.form.index : null;
    for (const a of S.col.apis) {
      const raw = isObj(a.raw) ? a.raw : {};
      const method = String(raw.method || '?').toUpperCase();
      const broken = !!a.error;
      const cb = el('input', {
        type: 'checkbox',
        checked: !broken && S.ticked.has(raw.name),
        disabled: broken,
        title: broken ? 'Fix this API before it can be run' : 'Include in the next run',
        'aria-label': `Include ${apiName(a)} in the next run`,
        onclick: (e) => e.stopPropagation(),
        onchange: (e) => {
          if (e.target.checked) S.ticked.add(raw.name); else S.ticked.delete(raw.name);
          updateRunButton();
        },
      });
      list.append(el('div', {
        class: 'api-row' + (openIndex === a.index ? ' sel' : '') + (broken ? ' broken' : ''),
        onclick: () => selectApi(a.index),
      },
      cb,
      el('span', { class: `meth m-${method.toLowerCase()}`, text: method }),
      el('span', { class: 'api-name', text: apiName(a), title: apiName(a) }),
      broken ? el('span', { class: 'warn-icon', title: a.error, text: '!' }) : null));
    }
    updateRunButton();
  }

  async function selectApi(index) {
    showTab('edit');
    if (S.form && S.form.kind === 'api' && S.form.index === index) return;
    if (!(await guardUnsaved())) return;
    openApiEditor(index);
  }

  function setAllTicks(on) {
    S.ticked = new Set(on ? validApis().map((a) => a.raw.name) : []);
    renderApiList();
    updateRunButton();
  }

  // ---- variables ----------------------------------------------------------------------

  async function refreshNeeded() {
    const seq = ++S.neededSeq;
    let vars = [];
    if (S.file && S.col && !S.col.file_error) {
      // Every variable the collection uses; each item lists the APIs that use it.
      const r = await api('POST', '/api/variables/needed', { file: S.file });
      if (seq !== S.neededSeq) return;
      if (r.ok) vars = r.data.variables;
      else toast(errText(r), true);
    }
    if (seq !== S.neededSeq) return;
    S.needed = vars;
    renderVars();
    updateRunButton();
  }

  const SOURCE_LABEL = { typed: 'typed', postman: 'from Postman', shell: 'from shell' };

  function varRow(name) {
    // `shown` is what the input holds when nothing is pending: '' while masked, the
    // revealed value while shown. Anything else is a typed value not yet saved.
    let shown = '';
    let revealed = false;
    // Not inside a <form>; the autocomplete/data-* attributes keep browser and
    // password-manager autofill/save prompts away from token values.
    const input = el('input', {
      type: 'password', autocomplete: 'new-password', spellcheck: 'false',
      'data-1p-ignore': 'true', 'data-lpignore': 'true', 'data-bwignore': 'true', 'data-form-type': 'other',
      'aria-label': `Value of ${name}`,
      title: 'Type a value and press Enter. An empty value falls back to the Postman/shell value.',
    });
    const btn = el('button', { class: 'icon small', text: 'Show' });
    const hide = () => {
      revealed = false;
      shown = '';
      input.value = '';
      input.type = 'password';
      btn.textContent = 'Show';
    };
    const save = async () => {
      if (input.value === shown) return; // nothing typed
      const value = input.value;
      hide();
      const r = await api('PUT', '/api/variables', { values: { [name]: value } });
      if (!r.ok) { toast(errText(r), true); return; }
      refreshNeeded();
    };
    // Keep focus in the input so a click on Show/Hide doesn't first blur-save; the click
    // saves a pending value itself.
    btn.addEventListener('mousedown', (e) => e.preventDefault());
    btn.addEventListener('click', async () => {
      if (input.value !== shown) { await save(); return; }
      if (revealed) { hide(); return; }
      const r = await api('POST', '/api/variables/reveal', { name });
      if (!r.ok) { toast(errText(r), true); return; }
      revealed = true;
      shown = r.data.value;
      input.type = 'text';
      input.value = shown;
      btn.textContent = 'Hide';
    });
    input.addEventListener('change', save);
    input.addEventListener('keydown', (e) => { if (e.key === 'Enter') save(); });
    const row = el('div', { class: 'var-row' }, el('code', { text: name, title: name }), input, btn);
    const use = el('div', { class: 'var-use muted small' });
    return { row, input, btn, use };
  }

  function usedByText(names) {
    const shown = names.slice(0, 3).join(', ');
    return `used by ${shown}${names.length > 3 ? ` +${names.length - 3} more` : ''}`;
  }

  function renderVars() {
    const box = $('vars');
    const names = new Set(S.needed.map((v) => v.name));
    for (const n of [...S.varRows.keys()]) if (!names.has(n)) S.varRows.delete(n);
    const rows = [];
    for (const v of S.needed) {
      let r = S.varRows.get(v.name);
      if (!r) { r = varRow(v.name); S.varRows.set(v.name, r); }
      r.input.placeholder = v.set ? `•••••• (${SOURCE_LABEL[v.source] || v.source})` : 'missing';
      r.input.classList.toggle('missing', !v.set);
      if (r.input.type === 'password') r.btn.disabled = !v.set;
      r.use.textContent = usedByText(v.apis);
      r.use.title = v.apis.join(', ');
      rows.push(r.row, r.use);
    }
    if (!rows.length) {
      rows.push(el('div', { class: 'muted small', text: S.file ? 'This collection uses no variables.' : 'Open a collection to see its variables.' }));
    }
    box.replaceChildren(...rows);
  }

  async function loadEnvFile(file) {
    const status = $('env-status');
    let env;
    try { env = await readJsonFile(file); } catch (e) { toast(e.message, true); return; }
    const r = await api('POST', '/api/variables/postman-env', { file: S.file, env });
    if (!r.ok) { toast(errText(r), true); return; }
    status.textContent = `Loaded ${plural(r.data.loaded, 'variable')}`;
    refreshNeeded();
  }

  // ---- editor: forms --------------------------------------------------------------

  function labeled(label, control, extra) {
    return el('div', {}, el('div', { class: 'label', text: label }), control, extra || null);
  }

  // Key/value rows (headers). get() -> [[key, value], ...] with blank keys dropped.
  function kvEditor(obj, keyPlaceholder) {
    const box = el('div', { class: 'kv' });
    const rows = [];
    const addRow = (k = '', v = '') => {
      const key = el('input', { type: 'text', value: k, placeholder: keyPlaceholder, spellcheck: 'false' });
      const val = el('input', { type: 'text', value: v, placeholder: 'value', spellcheck: 'false' });
      const entry = { key, val };
      const row = el('div', { class: 'kv-row' }, key, val, el('button', {
        class: 'icon', text: '×', title: 'Remove', type: 'button',
        onclick: () => { rows.splice(rows.indexOf(entry), 1); row.remove(); markChanged(); },
      }));
      rows.push(entry);
      box.insertBefore(row, addBtn);
      return entry;
    };
    const addBtn = el('button', {
      class: 'link small', text: '+ add', type: 'button',
      onclick: () => { addRow().key.focus(); markChanged(); },
    });
    box.append(addBtn);
    if (isObj(obj)) for (const [k, v] of Object.entries(obj)) addRow(k, v == null ? '' : String(v));
    return {
      el: box,
      get: () => rows.map((r) => [r.key.value.trim(), r.val.value]).filter(([k]) => k),
    };
  }

  // Build a mapping from kv rows, keeping the original value when only its type differs
  // (so e.g. a number in the YAML isn't rewritten as a string).
  function kvToObj(pairs, orig) {
    const out = {};
    for (const [k, v] of pairs) {
      out[k] = isObj(orig) && k in orig && String(orig[k]) === v ? orig[k] : v;
    }
    return out;
  }

  function numberOrThrow(text, what) {
    const n = Number(text);
    if (!text.trim() || Number.isNaN(n)) throw new Error(`${what} must be a number`);
    return n;
  }

  function setOrDelete(obj, key, value) {
    if (value === undefined) delete obj[key]; else obj[key] = value;
  }

  function thresholdInputs(orig) {
    const th = isObj(orig) ? orig : {};
    const p95 = el('input', { type: 'text', value: th.p95_ms ?? '', placeholder: 'none', inputmode: 'decimal' });
    const er = el('input', { type: 'text', value: th.error_rate ?? '', placeholder: 'none', inputmode: 'decimal' });
    const build = () => {
      const out = isObj(orig) ? copy(orig) : {};
      for (const [key, input, what] of [['p95_ms', p95, 'p95 threshold'], ['error_rate', er, 'Error-rate threshold']]) {
        const t = input.value.trim();
        if (!t) { delete out[key]; continue; }
        const n = numberOrThrow(t, what);
        out[key] = th[key] !== undefined && Number(th[key]) === n ? th[key] : n;
      }
      return Object.keys(out).length ? out : undefined;
    };
    return { p95, er, build };
  }

  function connectionSelect(value, emptyLabel) {
    return el('select', { value: value === 'reuse' || value === 'new' ? value : '' },
      el('option', { value: '', text: emptyLabel }),
      el('option', { value: 'reuse', text: 'reuse' }),
      el('option', { value: 'new', text: 'new' }));
  }

  // preset: a new API's starting fields (e.g. from Import cURL); ignored for an existing API.
  function apiForm(index, preset) {
    const entry = index == null ? null : S.col.apis.find((a) => a.index === index);
    const orig = entry ? (isObj(entry.raw) ? entry.raw : {}) : (isObj(preset) ? preset : {});
    const origMethod = String(orig.method || 'GET').toUpperCase();

    const name = el('input', { type: 'text', value: orig.name ?? '', placeholder: 'e.g. create_order', spellcheck: 'false' });
    const method = el('select', {}, METHODS.map((m) => el('option', { value: m, text: m })),
      METHODS.includes(origMethod) ? null : el('option', { value: origMethod, text: origMethod }));
    method.value = origMethod;
    const url = el('input', { type: 'text', value: orig.url ?? '', placeholder: '/v1/orders  or  https://host/path  or  ${BASE}/path', spellcheck: 'false' });
    const headers = kvEditor(orig.headers, 'Header');
    const hasBodyFile = 'body_file' in orig;
    const body = el('textarea', { rows: 8, spellcheck: 'false', placeholder: '{ "key": "value" }' });
    body.value = orig.body === undefined || orig.body === null ? '' : JSON.stringify(orig.body, null, 2);
    // Untouched body text keeps orig.body as loaded: a parse/stringify round trip would
    // turn 100.0 into 100 and round integers above 2^53, changing the request payload.
    const initialBody = body.value;
    const bodyErr = el('div', { class: 'parse-error' });
    const weight = el('input', { type: 'text', value: orig.weight ?? '', placeholder: '1', inputmode: 'decimal' });
    const timeout = el('input', { type: 'text', value: orig.timeout ?? '', placeholder: '30s' });
    const expectOrig = orig.expect_status;
    const expect = el('input', {
      type: 'text', placeholder: 'any < 400',
      value: Array.isArray(expectOrig) ? expectOrig.join(', ') : (expectOrig ?? ''),
    });
    const th = thresholdInputs(orig.thresholds);
    const conn = connectionSelect(orig.connection, 'from defaults');
    const error = el('div', { class: 'error-box', hidden: true });
    const dirtyEl = el('span', { class: 'muted small', text: 'Unsaved changes', hidden: true });

    const checkBody = () => {
      bodyErr.textContent = '';
      const t = body.value.trim();
      if (!t) return;
      try { JSON.parse(t); } catch (e) { bodyErr.textContent = `Not valid JSON: ${e.message}`; }
    };
    body.addEventListener('input', checkBody);
    checkBody();

    const bodyBlock = labeled('Body (JSON)', hasBodyFile
      ? el('div', { class: 'help' }, 'Body comes from body_file ', el('code', { text: String(orig.body_file) }), ' (edit that file directly).')
      : body, hasBodyFile ? null : bodyErr);
    const noBodyNote = el('div', { class: 'help', text: `No body for ${method.value}.` });
    const syncBody = () => {
      const none = NO_BODY.has(method.value);
      bodyBlock.hidden = none;
      noBodyNote.hidden = !none;
      noBodyNote.textContent = `No body for ${method.value}.`;
    };
    method.addEventListener('change', syncBody);
    syncBody();

    const isNew = index == null;
    const form = el('div', { class: 'form' },
      el('div', { class: 'row gap' }, el('h2', { text: isNew ? (preset ? 'New API (from cURL)' : 'New API') : apiName(entry) }), dirtyEl),
      entry && entry.error ? el('div', { class: 'warn-box' }, `This API can't be run yet: ${entry.error}`) : null,
      labeled('Name', name),
      labeled('Request', el('div', { class: 'req-line' }, method, url),
        el('div', { class: 'help', text: 'URL: absolute, /relative to the collection base_url, or ${VAR}-prefixed.' })),
      labeled('Headers', headers.el),
      bodyBlock, noBodyNote,
      el('div', { class: 'help' },
        'Fresh values per request: ', el('code', { text: '{{uuid}}' }), ' ', el('code', { text: '{{timestamp_ms}}' }), ' ',
        el('code', { text: '{{timestamp_s}}' }), ' ', el('code', { text: '{{random_int:MIN:MAX}}' }),
        ' · secrets: ', el('code', { text: '${VAR}' }), ' (values go in Variables, never in the file)'),
      el('div', { class: 'grid4' },
        labeled('Weight', weight), labeled('Timeout', timeout), labeled('Expect status', expect),
        labeled('Connection', conn), labeled('Threshold p95 (ms)', th.p95), labeled('Threshold error rate (0–1)', th.er)),
      error,
      el('div', { class: 'actions' },
        el('button', { class: 'primary', text: 'Save', onclick: () => saveEditor() }),
        isNew ? null : el('button', { text: 'Duplicate', onclick: () => duplicateApi(index) }),
        isNew ? null : el('button', { class: 'danger', text: 'Delete', onclick: () => deleteApi(index) })));

    const build = () => {
      const out = copy(orig);
      out.name = name.value.trim();
      out.method = String(orig.method || '').toUpperCase() === method.value ? orig.method : method.value;
      out.url = url.value.trim();
      const hdr = headers.get();
      setOrDelete(out, 'headers', hdr.length ? kvToObj(hdr, orig.headers) : undefined);
      if (NO_BODY.has(method.value)) {
        delete out.body;
      } else if (!hasBodyFile && body.value === initialBody && orig.body !== undefined) {
        out.body = orig.body;
      } else if (!hasBodyFile) {
        const t = body.value.trim();
        if (!t) delete out.body;
        else {
          try { out.body = JSON.parse(t, exactNumbers); } catch (e) { throw new Error(`Body is not valid JSON: ${e.message}`); }
        }
      }
      const w = weight.value.trim();
      setOrDelete(out, 'weight', w ? (orig.weight !== undefined && Number(orig.weight) === Number(w) ? orig.weight : numberOrThrow(w, 'Weight')) : undefined);
      const t = timeout.value.trim();
      setOrDelete(out, 'timeout', t ? (String(orig.timeout) === t ? orig.timeout : t) : undefined);
      const e = expect.value.trim();
      if (!e) delete out.expect_status;
      else {
        const codes = e.split(/[\s,]+/).filter(Boolean).map((s) => {
          if (!/^\d{3}$/.test(s)) throw new Error(`Expect status: '${s}' is not a status code`);
          return Number(s);
        });
        const was = Array.isArray(expectOrig) ? expectOrig.map(Number) : (expectOrig == null ? null : [Number(expectOrig)]);
        out.expect_status = was && JSON.stringify(was) === JSON.stringify(codes) ? expectOrig : codes;
      }
      setOrDelete(out, 'thresholds', th.build());
      setOrDelete(out, 'connection', conn.value || undefined);
      return out;
    };

    const snapshot = () => JSON.stringify([name.value, method.value, url.value, headers.get(), body.value,
      weight.value, timeout.value, expect.value, th.p95.value, th.er.value, conn.value]);

    return {
      // origName is the name in the file: a new API (even a preset one) has none yet
      kind: 'api', index, origName: entry && typeof orig.name === 'string' ? orig.name : null, el: form, build, snapshot, dirtyEl,
      title: () => name.value.trim() || orig.name || 'new API',
      showError: (msg) => { error.textContent = msg; error.hidden = !msg; },
      focus: () => name.focus(),
    };
  }

  function defaultsForm() {
    const orig = isObj(S.col.defaults) ? S.col.defaults : {};
    const baseUrl = el('input', { type: 'text', value: orig.base_url ?? '', placeholder: 'https://api.dev.example.com  or  ${BASE_URL}', spellcheck: 'false' });
    const headers = kvEditor(orig.headers, 'Header');
    const pod = el('input', { type: 'text', value: orig.pod_header ?? '', placeholder: 'e.g. X-Pod-Name', spellcheck: 'false' });
    const blockedOrig = orig.blocked_hosts;
    const blockedList = Array.isArray(blockedOrig) ? blockedOrig.map(String) : (blockedOrig ? [String(blockedOrig)] : []);
    const blocked = el('textarea', { rows: 3, spellcheck: 'false', placeholder: 'api.example.com\n*.prod.example.com' });
    blocked.value = blockedList.join('\n');
    const th = thresholdInputs(orig.thresholds);
    const conn = connectionSelect(orig.connection, 'not set (reuse)');
    const error = el('div', { class: 'error-box', hidden: true });
    const dirtyEl = el('span', { class: 'muted small', text: 'Unsaved changes', hidden: true });

    const form = el('div', { class: 'form' },
      el('div', { class: 'row gap' }, el('h2', { text: `Collection settings: ${S.file}` }), dirtyEl),
      el('div', { class: 'help', text: 'The file\'s defaults, applied to every API in this collection.' }),
      labeled('Base URL', baseUrl),
      labeled('Headers (every API; an API\'s own header wins)', headers.el),
      labeled('Pod header', pod, el('div', { class: 'help', text: 'Response header naming the serving pod; enables the per-pod tables.' })),
      labeled('Blocked hosts (one per line, * wildcards)', blocked,
        el('div', { class: 'help', text: 'The UI refuses to target these without a deliberate override. ~/.config/loadtool/config.yaml applies too.' })),
      el('div', { class: 'grid4' },
        labeled('Threshold p95 (ms)', th.p95), labeled('Threshold error rate (0–1)', th.er), labeled('Connection', conn)),
      error,
      el('div', { class: 'actions' }, el('button', { class: 'primary', text: 'Save', onclick: () => saveEditor() })));

    const build = () => {
      const out = copy(orig);
      const b = baseUrl.value.trim();
      setOrDelete(out, 'base_url', b ? (String(orig.base_url) === b ? orig.base_url : b) : undefined);
      const hdr = headers.get();
      setOrDelete(out, 'headers', hdr.length ? kvToObj(hdr, orig.headers) : undefined);
      const p = pod.value.trim();
      setOrDelete(out, 'pod_header', p || undefined);
      const hosts = blocked.value.split('\n').map((s) => s.trim()).filter(Boolean);
      setOrDelete(out, 'blocked_hosts', hosts.length
        ? (JSON.stringify(hosts) === JSON.stringify(blockedList) ? blockedOrig : hosts) : undefined);
      setOrDelete(out, 'thresholds', th.build());
      setOrDelete(out, 'connection', conn.value || undefined);
      return out;
    };
    const snapshot = () => JSON.stringify([baseUrl.value, headers.get(), pod.value, blocked.value,
      th.p95.value, th.er.value, conn.value]);
    return {
      kind: 'defaults', el: form, build, snapshot, dirtyEl,
      title: () => 'collection settings',
      showError: (msg) => { error.textContent = msg; error.hidden = !msg; },
      focus: () => baseUrl.focus(),
    };
  }

  // ---- editor: open / render / save -------------------------------------------------

  function setForm(form) {
    S.form = form;
    S.baseline = form ? form.snapshot() : null;
    renderEditor();
    renderApiList();
  }

  function openApiEditor(index) { if (S.col && !S.col.file_error) setForm(apiForm(index)); }
  // A new, unsaved API pre-filled from `preset`; it counts as unsaved until Save.
  function openPresetApiEditor(preset) {
    if (!S.col || S.col.file_error) return;
    setForm(apiForm(null, preset));
    S.baseline = '';  // never equals a snapshot: leaving prompts, as for typed-in edits
    markChanged();
  }
  function openDefaultsEditor() { if (S.col && !S.col.file_error) setForm(defaultsForm()); }

  function renderEditor() {
    const panel = $('panel-edit');
    if (S.form) {
      panel.replaceChildren(S.form.el);
    } else {
      let msg = 'Pick an API on the left, or add one with + API.';
      if (!S.file) msg = 'No collections yet. Create one from the Collection menu ("New collection…") or use Import Postman.';
      else if (S.col && S.col.file_error) msg = 'This collection file can\'t be read. Fix it in an editor, then reload the page.';
      panel.replaceChildren(el('div', { class: 'empty', text: msg }));
    }
    markChanged();
  }

  // 409: the file changed on disk since we loaded it.
  async function conflict(what) {
    return ask('Collection changed on disk', [
      el('p', {}, `${S.file} was changed outside the UI since it was loaded.`),
      el('p', { class: 'muted', text: `Reload discards your edits here and shows the file as it is now. Overwrite ${what}.` }),
    ], [
      { label: 'Cancel', value: null },
      { label: 'Reload', value: 'reload' },
      { label: 'Overwrite', value: 'overwrite', kind: 'primary' },
    ]);
  }

  // Index of the API named `name` in the (freshly reloaded) collection, or null.
  const indexOfName = (name) => {
    const a = S.col && S.col.apis.find((x) => isObj(x.raw) && x.raw.name === name);
    return a ? a.index : null;
  };

  async function saveEditor(force = false) {
    const F = S.form;
    if (!F || !S.col) return true;
    F.showError('');
    let raw;
    try { raw = F.build(); } catch (e) { F.showError(e.message); return false; }
    const prevCount = S.col.apis.length;
    const body = { version: S.col.version, force };
    let r;
    if (F.kind === 'defaults') r = await api('PUT', colPath('/defaults'), { ...body, defaults: raw });
    else if (F.index == null) r = await api('POST', colPath('/apis'), { ...body, api: raw });
    else r = await api('PUT', colPath(`/apis/${F.index}`), { ...body, api: raw });

    if (r.status === 409) {
      const choice = await conflict('saves your version of this ' + (F.kind === 'defaults' ? 'collection\'s settings' : 'API') + ' into the file as it is now');
      if (choice === 'reload') {
        await reloadCollection();
        if (F.kind === 'defaults') openDefaultsEditor();
        else {
          const i = F.origName == null ? null : indexOfName(F.origName);
          if (i == null) setForm(null); else openApiEditor(i);
        }
        return false;
      }
      if (choice !== 'overwrite') return false;
      // Positions may have moved in the edited file: find this API again by its name.
      await reloadCollection();
      if (F.kind === 'api' && F.index != null) F.index = F.origName == null ? null : indexOfName(F.origName);
      return saveEditor(true);
    }
    if (!r.ok) { F.showError(errText(r)); return false; }

    if (F.kind === 'api' && F.origName && raw.name !== F.origName && S.ticked.has(F.origName)) {
      S.ticked.delete(F.origName);
      S.ticked.add(raw.name);
    }
    const index = F.kind === 'api' ? (F.index == null ? prevCount : F.index) : null;
    await reloadCollection();
    if (F.kind === 'defaults') openDefaultsEditor(); else openApiEditor(index);
    toast('Saved');
    return true;
  }

  async function duplicateApi(index) {
    if (!(await guardUnsaved())) return;
    const entry = S.col.apis.find((a) => a.index === index);
    if (!entry || !isObj(entry.raw)) return;
    const raw = { ...copy(entry.raw), name: `${apiName(entry)}_copy` };
    let force = false;
    for (;;) {
      const r = await api('POST', colPath('/apis'), { version: S.col.version, api: raw, force });
      if (r.status === 409 && !force) {
        const choice = await conflict('adds the copy to the file as it is now');
        if (choice === 'reload') { await reloadCollection(); return; }
        if (choice !== 'overwrite') return;
        await reloadCollection();
        force = true;
        continue;
      }
      if (!r.ok) { toast(errText(r), true); return; }
      break;
    }
    await reloadCollection();
    openApiEditor(S.col.apis.length - 1);
    toast(`Added ${raw.name}`);
  }

  async function deleteApi(index) {
    const entry = S.col.apis.find((a) => a.index === index);
    if (!entry) return;
    const name = apiName(entry);
    const ok = await ask('Delete API', `Delete '${name}' from ${S.file}? This can't be undone from the UI.`, [
      { label: 'Cancel', value: false },
      { label: 'Delete', value: true, kind: 'danger-fill' },
    ]);
    if (!ok) return;
    let i = index;
    let force = false;
    for (;;) {
      const r = await api('DELETE', colPath(`/apis/${i}?version=${encodeURIComponent(S.col.version)}${force ? '&force=true' : ''}`));
      if (r.status === 409 && !force) {
        const choice = await conflict(`deletes '${name}' from the file as it is now`);
        await reloadCollection();
        if (choice !== 'overwrite') { setForm(null); return; }
        // Never delete by a stale position: find the API by name in the current file.
        const found = isObj(entry.raw) && typeof entry.raw.name === 'string' ? indexOfName(entry.raw.name) : null;
        if (found == null) { setForm(null); toast(`'${name}' is no longer in the file`, true); return; }
        i = found;
        force = true;
        continue;
      }
      if (!r.ok) { toast(errText(r), true); return; }
      break;
    }
    S.ticked.delete(entry.raw && entry.raw.name);
    S.form = null;
    await reloadCollection();
    setForm(null);
    toast(`Deleted ${name}`);
  }

  // ---- tabs ---------------------------------------------------------------------------

  function showTab(which) {
    $('tab-edit').classList.toggle('on', which === 'edit');
    $('tab-runs').classList.toggle('on', which === 'runs');
    $('panel-edit').hidden = which !== 'edit';
    $('panel-runs').hidden = which !== 'runs';
    if (which === 'runs') loadPastRuns();
  }

  // ---- run bar ------------------------------------------------------------------------

  const isRunning = () => !!S.run && S.run.state === 'running';

  function runBlockers() {
    const reasons = [];
    if (isRunning()) reasons.push('a run is in progress');
    if (!S.ticked.size) reasons.push('tick at least one API');
    const missing = S.needed.filter((v) => !v.set && v.apis.some((n) => S.ticked.has(n))).map((v) => v.name);
    if (missing.length) reasons.push(`missing ${missing.length === 1 ? 'variable' : 'variables'} ${missing.join(', ')}`);
    if (isDirty()) reasons.push(`unsaved edits to ${S.form.kind === 'defaults' ? 'collection settings' : S.form.title()}: save or discard them first`);
    return reasons;
  }

  function updateRunButton() {
    const btn = $('run-btn');
    const n = S.ticked.size;
    btn.textContent = `▶ Run ${plural(n, 'API')}`;
    const reasons = runBlockers();
    btn.disabled = reasons.length > 0;
    const tip = reasons.length ? `Can't run: ${reasons.join('; ')}` : `Run the ${plural(n, 'ticked API')}`;
    btn.title = tip;
    $('run-wrap').title = tip; // disabled buttons don't always show their own tooltip
    $('run-reason').textContent = reasons.length && n ? `Can't run: ${reasons.join('; ')}` : '';
  }

  function runError(msg) {
    const b = $('run-error');
    b.textContent = msg || '';
    b.hidden = !msg;
  }

  function runBody() {
    const order = validApis().map((a) => a.raw.name).filter((n) => S.ticked.has(n));
    return {
      file: S.file,
      apis: order,
      rate: $('rate').value.trim(),
      duration: $('duration').value.trim(),
      connection: $('connection').value || null,
    };
  }

  async function confirmRun(plan, notice) {
    const blocked = plan.blocked_hosts || [];
    const content = [];
    if (notice) content.push(el('div', { class: 'error-box', text: notice }));
    content.push(el('pre', { class: 'confirm', text: plan.confirmation }));
    for (const w of plan.warnings || []) content.push(el('div', { class: 'warn-box', text: `Warning: ${w}` }));
    let check = null;
    if (blocked.length) {
      check = el('input', { type: 'checkbox' });
      content.push(el('div', { class: 'blocked' },
        el('strong', { text: `Blocked host: ${blocked.join(', ')}` }),
        el('div', { text: 'This target matches blocked_hosts (the collection settings or ~/.config/loadtool/config.yaml): it is marked as a host that must not be load-tested.' }),
        el('label', {}, check, `I really mean to load-test ${blocked.join(', ')}`)));
    }
    const m = modal('Start this run?', content, [
      { label: 'Cancel', value: false },
      blocked.length
        ? { label: 'Run anyway', value: true, kind: 'danger-fill', disabled: true }
        : { label: 'Run', value: true, kind: 'primary' },
    ]);
    if (check) check.addEventListener('change', () => { m.btns.true.disabled = !check.checked; });
    return m.done;
  }

  async function startRun() {
    if (runBlockers().length) return;
    runError('');
    const body = runBody();
    const btn = $('run-btn');
    btn.disabled = true;
    try {
      let r;
      let notice = null;
      for (;;) {
        const plan = await api('POST', '/api/runs/plan', body);
        if (!plan.ok) { runError(errText(plan)); return; }
        if (!(await confirmRun(plan.data, notice))) return;
        // Send back exactly what the dialog showed (blocked hosts only reach here via the
        // checkbox); the server refuses if a fresh plan targets anything else.
        r = await api('POST', '/api/runs', {
          ...body,
          confirmed_hosts: plan.data.hosts || [],
          confirmed_blocked_hosts: plan.data.blocked_hosts || [],
        });
        if (r.status === 409 && errText(r) === HOSTS_CHANGED) { notice = errText(r); continue; }
        break;
      }
      if (!r.ok) {
        if (r.data && Array.isArray(r.data.blocked_hosts)) {
          runError(`Not started: ${r.data.blocked_hosts.join(', ')} is a blocked host. Click Run again to review and confirm.`);
        } else {
          runError(errText(r));
        }
        if (r.status === 409) pollNow();
        return;
      }
      S.viewing = null;
      $('report').replaceChildren();
      showTab('runs');
      pollNow();
    } finally {
      updateRunButton();
    }
  }

  // ---- runs tab -------------------------------------------------------------------------

  function pollNow() {
    clearTimeout(S.pollTimer);
    S.pollTimer = null;
    pollCurrent();
  }

  async function pollCurrent() {
    const r = await api('GET', '/api/runs/current');
    const prev = S.run;
    if (r.ok) S.run = r.data;
    renderCurrent();
    updateRunButton();
    if (isRunning() || !r.ok) {
      clearTimeout(S.pollTimer);
      S.pollTimer = setTimeout(pollCurrent, 1000);
    } else if (prev && prev.state === 'running') {
      // just finished: show its report and refresh the past-runs list
      S.viewing = null;
      renderFinished();
      loadPastRuns();
    }
  }

  function renderCurrent() {
    const box = $('current');
    const run = S.run;
    if (!run || run.state === 'idle') { box.replaceChildren(); return; }
    if (run.state === 'running') {
      const pct = run.duration_s ? Math.min(100, (100 * (run.elapsed_s || 0)) / run.duration_s) : 0;
      const stopping = S.stopRequested === run.id;
      const stop = el('button', { class: 'danger-fill', text: stopping ? 'Stopping…' : '■ Stop', disabled: stopping });
      stop.addEventListener('click', async () => {
        S.stopRequested = run.id;
        stop.disabled = true;
        stop.textContent = 'Stopping…';
        const s = await api('POST', '/api/runs/current/stop');
        if (!s.ok) toast(errText(s), true);
        pollNow();
      });
      const live = run.dashboard_url && /^http:\/\/127\.0\.0\.1:\d+$/.test(run.dashboard_url)
        ? el('a', { href: run.dashboard_url, target: '_blank', rel: 'noopener noreferrer', text: 'Live charts ↗' })
        : null;
      box.replaceChildren(el('div', { class: 'card' },
        el('div', { class: 'row gap wrap' },
          el('strong', { text: 'Running' }),
          el('span', { text: (run.apis || []).join(' + ') }),
          el('span', { class: 'muted', text: `· ${fmtInt(run.rate)}/s · ${fmtSecs(run.elapsed_s)} / ${fmtSecs(run.duration_s)}` }),
          el('span', { class: 'spacer' }), stop),
        el('div', { class: 'progress' }, el('i', { style: `width:${pct.toFixed(1)}%` })),
        el('div', { class: 'row gap wrap muted' },
          el('span', { text: `Target: ${(run.hosts || []).join(', ') || '-'}` }),
          live ? el('span', { text: '·' }) : null, live,
          el('span', { text: '· k6 live dashboard (while the run lasts)' }))));
      return;
    }
    if (run.state === 'failed') {
      box.replaceChildren(el('div', { class: 'card' },
        el('div', { class: 'bad', text: 'The last run failed' }),
        el('pre', { class: 'error-box', text: run.error || 'unknown error' }),
        run.folder ? el('div', { class: 'muted small', text: `Results folder: ${run.folder}` }) : null));
    } else {
      box.replaceChildren(); // finished: the report is shown in #report
    }
    if (!S.viewing && !$('report').hasChildNodes()) renderFinished();
  }

  function renderFinished() {
    const run = S.run;
    // a run k6 failed still has a (usually empty) report: show it for the record
    if (!run || (run.state !== 'finished' && run.state !== 'failed') || !run.report) return;
    const started = run.started_at ? new Date(run.started_at * 1000) : null;
    $('report').replaceChildren(reportCard(run.report, {
      id: run.folder,
      title: 'Last run',
      time: started ? started.toLocaleString() : '',
    }));
    markPastSelection();
  }

  function reportCard(rep, meta) {
    const apis = Array.isArray(rep.apis) ? rep.apis : [];
    const breaches = Array.isArray(rep.breaches) ? rep.breaches : [];
    let badge;
    if (rep.interrupted) badge = el('span', { class: 'bad', text: 'INTERRUPTED (partial results)' });
    else if (rep.k6_exit_code) badge = el('span', { class: 'bad', text: `k6 FAILED (exit code ${rep.k6_exit_code})` });
    else if (breaches.length) badge = el('span', { class: 'bad', text: `${breaches.length} threshold ${breaches.length === 1 ? 'breach' : 'breaches'}` });
    else if (rep.thresholds_configured) badge = el('span', { class: 'ok', text: 'All thresholds passed' });
    else badge = el('span', { class: 'muted', text: 'no thresholds set' });

    const head = el('div', { class: 'report-head' },
      el('span', { class: 'section-title', text: meta.title || 'Report' }),
      meta.time ? el('span', { class: 'muted', text: meta.time }) : null,
      el('span', { class: 'muted', text: `${fmtInt(rep.total_rate)}/s · ${fmtSecs(rep.duration_s)} · connection ${rep.connection || '-'}` }),
      badge);

    const cols = ['API', 'Target/s', 'Achieved/s', 'Requests', 'Dropped', 'p50 ms', 'p90 ms', 'p95 ms', 'p99 ms', 'max ms', 'Errors', 'Status codes', 'Network errors'];
    const textCols = new Set(['API', 'Status codes', 'Network errors']);
    const table = el('table', { class: 'data' },
      el('thead', {}, el('tr', {}, cols.map((c) => el('th', { class: textCols.has(c) ? '' : 'num', text: c })))),
      el('tbody', {}, apis.map((a) => {
        const under = !rep.interrupted && a.achieved_rate < UNDER_DELIVERY_RATIO * a.target_rate;
        return el('tr', {},
          el('td', { text: a.name }),
          el('td', { class: 'num', text: fmtInt(a.target_rate) }),
          el('td', { class: 'num' + (under ? ' bad' : ''), text: a.achieved_rate == null ? '-' : Number(a.achieved_rate).toFixed(1) }),
          el('td', { class: 'num', text: fmtInt(a.requests) }),
          el('td', { class: 'num' + (a.dropped ? ' bad' : ''), text: fmtInt(a.dropped) }),
          el('td', { class: 'num', text: fmtMs(a.p50) }),
          el('td', { class: 'num', text: fmtMs(a.p90) }),
          el('td', { class: 'num', text: fmtMs(a.p95) }),
          el('td', { class: 'num', text: fmtMs(a.p99) }),
          el('td', { class: 'num', text: fmtMs(a.max) }),
          el('td', { class: 'num' + (a.errors ? ' bad' : ''), text: fmtPct(a.error_rate) }),
          el('td', { text: fmtCounts(a.status_counts) }),
          el('td', { text: fmtCounts(a.network_errors) }));
      })));

    const notes = [];
    if (apis.some((a) => a.dropped)) {
      notes.push(el('div', { class: 'error-box', text: 'Some requests were dropped: k6 ran out of virtual users — the service is slow at this rate; try a lower rate.' }));
    }
    if (!rep.interrupted) {
      for (const a of apis) {
        if (a.achieved_rate < UNDER_DELIVERY_RATIO * a.target_rate) {
          notes.push(el('div', { class: 'error-box', text: `${a.name}: achieved ${Number(a.achieved_rate).toFixed(1)}/s is below target ${a.target_rate}/s — the requested load was not delivered.` }));
        }
      }
    }
    for (const b of breaches) notes.push(el('div', { class: 'bad', text: `✗ ${b}` }));
    if (rep.thresholds_configured && !breaches.length) notes.push(el('div', { class: 'ok-box', text: 'All thresholds passed' }));

    const pods = [];
    for (const a of apis) {
      if (!Array.isArray(a.pods)) continue;
      pods.push(el('div', { class: 'section-title', style: 'margin-top:12px', text: `${a.name}: requests by ${rep.pod_header || 'pod'}` }),
        el('div', { class: 'table-wrap' }, el('table', { class: 'data' },
          el('thead', {}, el('tr', {}, el('th', { text: rep.pod_header || 'pod' }), el('th', { class: 'num', text: 'Requests' }),
            el('th', { class: 'num', text: 'Share' }), el('th', { class: 'num', text: 'p95 ms' }), el('th', { text: 'Status codes' }))),
          el('tbody', {}, a.pods.map((p) => el('tr', {},
            el('td', { text: p.value }), el('td', { class: 'num', text: fmtInt(p.requests) }),
            el('td', { class: 'num', text: fmtPct(p.share, 1) }), el('td', { class: 'num', text: fmtMs(p.p95) }),
            el('td', { text: fmtCounts(p.status_counts) })))))));
    }

    const links = meta.id ? el('div', { class: 'links small' },
      el('a', { href: `/files/${encodeURIComponent(meta.id)}/dashboard.html`, target: '_blank', rel: 'noopener', text: 'Charts (dashboard.html) ↗' }),
      el('span', { class: 'muted', text: '(k6 skips the charts for very short runs)' }),
      el('span', { class: 'muted' }, 'Folder: ', el('code', { text: meta.id }))) : null;

    return el('div', { class: 'card' }, head, el('div', { class: 'table-wrap' }, table), notes, pods, links);
  }

  async function loadPastRuns() {
    const box = $('past');
    const r = await api('GET', '/api/runs');
    if (!r.ok) { box.replaceChildren(el('div', { class: 'error-box', text: errText(r) })); return; }
    if (!r.data.length) { box.replaceChildren(el('div', { class: 'muted small', text: 'No runs yet.' })); return; }
    const cls = { pass: 'ok', breach: 'bad', interrupted: 'warn', done: 'muted', 'k6 failed': 'bad' };
    box.replaceChildren(el('div', { class: 'table-wrap' }, el('table', { class: 'data clickable' },
      el('thead', {}, el('tr', {}, ['Time', 'APIs', 'Rate × duration', 'Result'].map((c) => el('th', { text: c })))),
      el('tbody', {}, r.data.map((run) => el('tr', {
        'data-id': run.id, title: `Show the report of ${run.id}`,
        onclick: () => viewPastRun(run.id),
      },
      el('td', { text: fmtTime(run.time) || run.id }),
      el('td', { text: (run.apis || []).join(' + ') }),
      el('td', { text: `${fmtInt(run.rate)}/s × ${fmtSecs(run.duration_s)}` }),
      el('td', { class: cls[run.status] || '', text: run.status })))))));
    markPastSelection();
  }

  function markPastSelection() {
    const current = S.viewing || (S.run && S.run.report ? S.run.folder : null);
    for (const tr of $('past').querySelectorAll('tbody tr')) tr.classList.toggle('sel', tr.getAttribute('data-id') === current);
  }

  async function viewPastRun(id) {
    const r = await api('GET', `/api/runs/${encodeURIComponent(id)}`);
    if (!r.ok) { toast(errText(r), true); return; }
    S.viewing = id;
    $('report').replaceChildren(reportCard(r.data.report, { id: r.data.id, title: 'Report', time: fmtTime(r.data.time) }));
    markPastSelection();
    $('report').scrollIntoView({ behavior: 'smooth', block: 'start' });
  }

  // ---- Postman import ---------------------------------------------------------------

  async function importDialog() {
    const colInput = el('input', { type: 'file', accept: '.json,application/json' });
    const envInput = el('input', { type: 'file', accept: '.json,application/json' });
    const preview = el('div');
    const err = el('div', { class: 'error-box', hidden: true });
    const st = { collection: null, env: null, data: null, checks: [], fileInput: null };
    let imported = null;

    const showErr = (msg) => { err.textContent = msg || ''; err.hidden = !msg; };
    const selected = () => st.checks.filter((c) => c.box.checked).map((c) => c.id);
    const updateCount = () => {
      const n = selected().length;
      m.btns.import.textContent = `Import ${n}`;
      m.btns.import.disabled = !st.data || n === 0;
    };

    const renderPreview = () => {
      const p = st.data;
      st.checks = [];
      const rows = p.items.map((it) => {
        const box = el('input', { type: 'checkbox', checked: !it.skipped, disabled: it.skipped, onchange: updateCount });
        if (!it.skipped) st.checks.push({ id: it.id, box });
        return el('tr', { class: it.skipped ? 'skipped' : '' },
          el('td', {}, box),
          el('td', {}, el('div', { text: it.name || it.source_name }),
            it.name && it.name !== it.source_name ? el('div', { class: 'muted small', text: it.source_name }) : null),
          el('td', { class: 'mono', text: it.method }),
          el('td', { class: 'mono', text: it.url }),
          el('td', {}, it.skipped ? el('div', { class: 'bad small', text: 'skipped' }) : null,
            it.warnings.length ? el('ul', { class: 'small warn' }, it.warnings.map((w) => el('li', { text: w }))) : null));
      });
      st.fileInput = el('input', { type: 'text', value: p.suggested_file, spellcheck: 'false' });
      const skipped = p.items.filter((i) => i.skipped).length;
      preview.replaceChildren(
        el('div', {}, el('strong', { text: p.collection_name }), el('span', { class: 'muted', text: ` · ${plural(p.items.length, 'request')}${skipped ? `, ${skipped} skipped` : ''}` })),
        p.base_url ? el('div', { class: 'small' }, 'Shared URL prefix → defaults.base_url: ', el('code', { text: p.base_url })) : null,
        p.script_count ? el('div', { class: 'warn-box', text: `${plural(p.script_count, 'pre-request/test script')} ignored (loadtool doesn't run Postman scripts).` }) : null,
        p.variables.length ? el('div', { class: 'small' }, 'Variables (values kept in memory only, never written to the file): ',
          p.variables.map((v, i) => [i ? ', ' : '', el('code', { text: `\${${v}}` })])) : null,
        el('div', { class: 'table-wrap' }, el('table', { class: 'data import-table' },
          el('thead', {}, el('tr', {}, ['', 'Name', 'Method', 'URL', 'Warnings'].map((c) => el('th', { text: c })))),
          el('tbody', {}, rows))),
        labeled('New collection file', st.fileInput, el('div', { class: 'help', text: 'Created in the collections folder; must not exist yet.' })));
      updateCount();
    };

    const refresh = async () => {
      showErr('');
      if (!st.collection) return;
      const r = await api('POST', '/api/import/preview', { collection: st.collection, env: st.env });
      if (!r.ok) { st.data = null; preview.replaceChildren(); updateCount(); showErr(errText(r)); return; }
      st.data = r.data;
      renderPreview();
    };

    colInput.addEventListener('change', async () => {
      st.collection = null; st.data = null; preview.replaceChildren(); updateCount();
      const f = colInput.files[0];
      if (!f) return;
      try { st.collection = await readJsonFile(f); } catch (e) { showErr(e.message); return; }
      await refresh();
    });
    envInput.addEventListener('change', async () => {
      st.env = null;
      const f = envInput.files[0];
      if (f) {
        try { st.env = await readJsonFile(f); } catch (e) { showErr(e.message); return; }
      }
      await refresh();
    });

    const m = modal('Import Postman collection', [
      labeled('Collection export (v2.1 .json)', colInput),
      labeled('Environment (optional, .json)', envInput),
      err, preview,
    ], [
      { label: 'Cancel', value: null },
      {
        label: 'Import 0', value: 'import', kind: 'primary', disabled: true,
        action: async () => {
          showErr('');
          const r = await api('POST', '/api/import', {
            collection: st.collection, env: st.env, file: st.fileInput.value.trim(), selected: selected(),
          });
          if (!r.ok) { showErr(errText(r)); return false; }
          imported = r.data.file;
          return true;
        },
      },
    ], { wide: true });

    if ((await m.done) !== 'import' || !imported) return;
    toast(`Imported into ${imported}`);
    if (await guardUnsaved()) await loadCollections(imported);
    else await refreshCollectionList(); // keep the open editor and its edits
  }

  // ---- cURL import ------------------------------------------------------------------

  // The pasted command usually carries a live token: it stays in this dialog's textarea
  // (cleared on close), goes to the server once per Preview, and is never stored or logged.
  // The server answers with the API mapping and variable *names* only.
  async function curlDialog() {
    if (!S.file || !S.col || S.col.file_error) return;
    const file = S.file;
    const input = el('textarea', {
      rows: 8, spellcheck: 'false', autocomplete: 'off', autocapitalize: 'off', autocorrect: 'off',
      'data-1p-ignore': 'true', 'data-lpignore': 'true', 'data-bwignore': 'true', 'data-form-type': 'other',
      'aria-label': 'curl command', placeholder: "curl 'https://api.example.com/v1/orders' -H 'authorization: …'",
    });
    const preview = el('div');
    const err = el('div', { class: 'error-box', hidden: true });
    let data = null;     // last preview: {api, variables, warnings}
    let nameInput = null;

    const showErr = (msg) => { err.textContent = msg || ''; err.hidden = !msg; };
    const clearPreview = () => {
      data = null;
      nameInput = null;
      preview.replaceChildren();
      m.btns.add.disabled = true;  // only called once the modal exists
    };

    const renderPreview = () => {
      const a = data.api;
      const headers = Object.entries(isObj(a.headers) ? a.headers : {});
      nameInput = el('input', { type: 'text', value: a.name, spellcheck: 'false', autocomplete: 'off' });
      preview.replaceChildren(
        labeled('Name', nameInput),
        labeled('Request', el('div', { class: 'mono', text: `${a.method} ${a.url}` }),
          'body' in a ? el('div', { class: 'help', text: 'with a JSON body (shown in the editor)' }) : null),
        headers.length
          ? labeled('Headers', el('div', { class: 'table-wrap' }, el('table', { class: 'data' },
            el('tbody', {}, headers.map(([k, v]) => el('tr', {},
              el('td', { class: 'mono', text: k }), el('td', { class: 'mono', text: String(v) })))))))
          : null,
        data.variables.length
          ? el('div', { class: 'small' }, 'Secrets moved to variables (values kept in memory only, never written to the file): ',
            data.variables.map((v, i) => [i ? ', ' : '', el('code', { text: `\${${v}}` })]))
          : null,
        data.warnings.length
          ? el('div', { class: 'warn-box' }, el('ul', { class: 'small' }, data.warnings.map((w) => el('li', { text: w }))))
          : null);
      m.btns.add.disabled = false;
    };

    input.addEventListener('input', () => { if (data) clearPreview(); showErr(''); });

    const m = modal('Import cURL', [
      el('div', { class: 'help', text: 'Paste one curl command, e.g. Chrome DevTools → Network → right-click a request → Copy → Copy as cURL (on Windows: Copy as cURL (bash)). Secret header/query values become in-memory variables when you press Preview.' }),
      input, err, preview,
    ], [
      { label: 'Cancel', value: null },
      {
        label: 'Preview', value: 'preview',
        action: async () => {
          showErr('');
          clearPreview();
          const sent = input.value;
          const r = await api('POST', '/api/import/curl', { file, curl: sent }, { exact: true });
          if (input.value !== sent) return false;  // edited meanwhile: that answer is stale
          if (!r.ok) { showErr(errText(r)); return false; }
          data = r.data;
          renderPreview();
          refreshNeeded(); // a ticked API may use a variable this import just set
          return false;    // stay open for review
        },
      },
      {
        label: 'Add to collection', value: 'add', kind: 'primary', disabled: true,
        action: async () => {
          if (!data || S.file !== file) return false;
          return guardUnsaved();
        },
      },
    ], { wide: true });

    const choice = await m.done;
    input.value = '';  // holds secrets: never keep it around
    if (choice !== 'add' || !data || S.file !== file) return;
    showTab('edit');
    openPresetApiEditor({ ...data.api, name: nameInput ? nameInput.value.trim() : data.api.name });
    if (S.form) S.form.focus();
  }

  // ---- wiring ---------------------------------------------------------------------------

  function wire() {
    $('collection').addEventListener('change', async (e) => {
      const v = e.target.value;
      e.target.value = S.file || '';
      if (v === '__new__') { if (await guardUnsaved()) await newCollection(); return; }
      if (v === S.file) return;
      if (await guardUnsaved()) await openCollection(v);
    });
    $('add-api').addEventListener('click', async () => {
      showTab('edit');
      if (!(await guardUnsaved())) return;
      openApiEditor(null);
      S.form && S.form.focus();
    });
    $('import-postman').addEventListener('click', importDialog);
    $('import-curl').addEventListener('click', curlDialog);
    $('select-all').addEventListener('click', () => setAllTicks(true));
    $('select-none').addEventListener('click', () => setAllTicks(false));
    $('open-settings').addEventListener('click', async () => {
      showTab('edit');
      if (S.form && S.form.kind === 'defaults') return;
      if (await guardUnsaved()) openDefaultsEditor();
    });
    $('load-env').addEventListener('click', () => $('env-file').click());
    $('env-file').addEventListener('change', async (e) => {
      const f = e.target.files[0];
      e.target.value = '';
      if (f) await loadEnvFile(f);
    });
    $('tab-edit').addEventListener('click', () => showTab('edit'));
    $('tab-runs').addEventListener('click', () => showTab('runs'));
    $('refresh-runs').addEventListener('click', loadPastRuns);
    $('run-btn').addEventListener('click', startRun);
    const panel = $('panel-edit');
    panel.addEventListener('input', markChanged);
    panel.addEventListener('change', markChanged);
    document.addEventListener('keydown', (e) => {
      if ((e.metaKey || e.ctrlKey) && e.key === 's' && S.form && !document.querySelector('dialog[open]')) {
        e.preventDefault();
        saveEditor();
      }
    });
  }

  async function init() {
    wire();
    updateRunButton();
    await loadCollections();
    const r = await api('GET', '/api/runs/current');
    if (r.ok) {
      S.run = r.data;
      if (isRunning()) showTab('runs');
    }
    pollNow();
  }

  init();
})();
