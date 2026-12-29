'use strict';
/* Web Scrap UI. Talks to the on-device Python engine through window.Android (the APK) or,
   in automated tests only, through a local test bridge. */
const native = window.Android || null;
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
const bytes = n => { n = Number(n) || 0; const u = ['B', 'KB', 'MB', 'GB', 'TB']; let i = 0; while (n >= 1024 && i < 4) { n /= 1024; i++; } return `${i ? n.toFixed(1) : n} ${u[i]}`; };
const num = n => (Number(n) || 0).toLocaleString('en-IN');
const store = {
  get(k, d) { try { return localStorage.getItem('ws.' + k) ?? d; } catch (e) { return d; } },
  set(k, v) { try { localStorage.setItem('ws.' + k, v); } catch (e) { /* preference only */ } }
};

/* ---------- bridge ---------- */
const pending = new Map();
let seq = 0;
window.__resolve = (id, json) => { const done = pending.get(id); if (done) { pending.delete(id); done(json); } };

function raw(method, path, body) {
  if (native) {
    return new Promise(resolve => {
      const id = 'r' + (++seq);
      pending.set(id, resolve);
      native.call(id, method, path, body ? JSON.stringify(body) : '');
    });
  }
  return fetch('/__api', {method: 'POST', body: JSON.stringify({method, path, body: body ? JSON.stringify(body) : ''})}).then(r => r.text());
}
async function api(method, path, body) {
  const out = JSON.parse(await raw(method, path, body));
  if (out.error) throw new Error(out.error);
  if (out.data && out.data.error && out.data.ok === undefined && !out.data.url) throw new Error(out.data.error);
  return out.data;
}
const get = path => api('GET', path);
const post = (path, body = {}) => api('POST', path, body);

/* ---------- small UI pieces ---------- */
let toastTimer = 0;
function toast(message, bad) {
  const el = $('#toast');
  el.textContent = message;
  el.className = 'toast' + (bad ? ' bad' : '');
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, bad ? 5000 : 2600);
}
function sheet(title, html) {
  $('#sheetTitle').textContent = title;
  $('#sheetBody').innerHTML = html;
  $('#sheetBack').hidden = false;
}
const closeSheet = () => { $('#sheetBack').hidden = true; $('#sheetBody').innerHTML = ''; };
function setHtml(el, html) { if (el.__html !== html) { el.__html = html; el.innerHTML = html; return true; } return false; }

function copyText(text) {
  if (native) native.copy(text);
  else if (navigator.clipboard) navigator.clipboard.writeText(text).catch(() => {});
  toast('Copied');
}
let lastFile = null;
function fileSheet(f) {
  lastFile = f;
  window.__lastFile = f;
  sheet(f.name, `<p class="muted">${bytes(f.size)}${f.truncated ? ` · only part of ${num(f.total)} files fits in one ZIP` : ''}</p>
    <div class="row wrap"><button class="btn primary" data-action="fileSave">Save to phone</button>
    <button class="btn" data-action="fileShare">Share</button><button class="btn" data-action="fileOpen">Open with…</button></div>`);
}

/* ---------- appearance ---------- */
function systemDark() {
  if (native) return native.systemDark();
  return matchMedia('(prefers-color-scheme: dark)').matches;
}
function applyAppearance(dark) {
  const pref = store.get('theme', 'system');
  const theme = pref === 'system' ? ((dark ?? systemDark()) ? 'dark' : 'light') : pref;
  const root = document.documentElement;
  root.dataset.theme = theme;
  root.dataset.accent = store.get('accent', 'green');
  root.dataset.size = store.get('size', 'normal');
  root.dataset.density = store.get('density', 'comfortable');
  const bg = getComputedStyle(root).getPropertyValue('--bg').trim();
  const hex = bg.length === 4 ? '#' + [...bg.slice(1)].map(c => c + c).join('') : bg;
  if (native) {
    native.setChrome(hex, theme !== 'light');
    native.keepScreenOn(store.get('awake', '') === '1');
  }
  for (const [seg, key, def] of [['#themeSeg', 'theme', 'system'], ['#sizeSeg', 'size', 'normal'], ['#densitySeg', 'density', 'comfortable'], ['#accentSeg', 'accent', 'green']]) {
    $$('button', $(seg)).forEach(b => b.classList.toggle('on', b.dataset.v === store.get(key, def)));
  }
}
window.__systemTheme = dark => applyAppearance(dark);

/* ---------- navigation ---------- */
const TITLES = {home: 'Web Scrap', tools: 'Tools', library: 'Library', network: 'Network', settings: 'Settings'};
const PAGES = [
  ['appearance', 'Appearance', 'Theme, colour, text size'],
  ['engine', 'Scraping engine', 'HTTP client, browser, timeouts'],
  ['performance', 'Performance', 'Parallel downloads, browsers, tabs'],
  ['checks', 'Bot checks and robots.txt', 'Waiting, your help, skipping'],
  ['output', 'Output and AI data', 'Redaction and chunking'],
  ['storage', 'Storage and Hugging Face', 'Where files are kept, sync'],
  ['network', 'Connection behaviour', 'Automatic recovery'],
  ['notify', 'Notifications and webhooks', 'Telegram, Discord, Slack'],
  ['background', 'Background and battery', 'Keep long jobs running'],
  ['privacy', 'Privacy and politeness', 'Bot identity and contact'],
  ['logs', 'Logs and diagnostics', 'Engine status and activity'],
  ['about', 'About', 'Version and components'],
  ['danger', 'Delete data', 'Remove everything']
];
let tab = 'home';
let page = '';
let tool = 'scan';
let state = null;

function showTab(name) {
  tab = name;
  page = '';
  $$('.screen').forEach(s => { s.hidden = s.id !== 'screen-' + name; });
  $$('.tabbar button').forEach(b => b.classList.toggle('on', b.dataset.arg === name));
  showPage('');
  $('#main').scrollTop = 0;
  if (name === 'library') loadTree(false);
  if (name === 'network') loadNetwork();
  render();
}
function showPage(name) {
  page = name;
  $('#settingsMenu').hidden = !!name;
  $$('.subpage').forEach(p => { p.hidden = p.dataset.page !== name; });
  $('#backBtn').hidden = !name;
  $('#title').textContent = name ? PAGES.find(p => p[0] === name)[1] : TITLES[tab];
  if (name) {
    $('#main').scrollTop = 0;
    fillSettings().catch(e => toast(e.message, true));
  }
}
function showTool(name) {
  tool = name;
  $$('#toolTabs button').forEach(b => b.classList.toggle('on', b.dataset.v === name));
  $$('[data-tool]').forEach(d => { d.hidden = d.dataset.tool !== name; });
  render();
}
window.__back = () => {
  if (!$('#sheetBack').hidden) { closeSheet(); return true; }
  if (page) { showPage(''); return true; }
  if (tab !== 'home') { showTab('home'); return true; }
  return false;
};
window.__shared = text => {
  const url = (String(text).match(/https?:\/\/\S+/) || [String(text).trim()])[0];
  showTab('home');
  $('#newSites').value = url;
  $('#scanSite').value = url;
  $('#iUrl').value = url;
  toast('Address added');
};

/* ---------- home ---------- */
const RUNNING = ['running', 'queued'];
function jobCard(j) {
  const limit = j.limit || 1;
  const pct = Math.min(100, Math.round(100 * (j.status === 'completed' ? limit : (j.done || 0)) / limit));
  const running = RUNNING.includes(j.status);
  const bits = [`${num(j.done)} of ${num(j.limit)} saved`];
  if (j.failed) bits.push(`${num(j.failed)} failed`);
  if (j.skipped) bits.push(`${num(j.skipped)} skipped`);
  if (j.bytes) bits.push(bytes(j.bytes));
  if (running && j.ppm) bits.push(`${j.ppm}/min`);
  const id = esc(j.id);
  const openSite = !running && (j.status === 'blocked' || String(j.message || '').includes('Open site'))
    ? `<button class="btn small primary" data-action="openSite" data-arg="${esc(j.site)}">Open site</button>` : '';
  return `<div class="card"><div class="title-line"><strong>${esc(j.site)}</strong><span class="badge ${esc(j.status)}">${esc(j.status)}</span></div>
    <div class="muted">${id}${j.route ? ' · ' + esc(j.route) : ''}${running && j.step ? ' · ' + esc(String(j.step).replace(/^\d /, '')) : ''}</div>
    <div class="bar"><i style="width:${pct}%"></i></div><div class="muted">${bits.join(' · ')}</div>
    ${j.message ? `<div class="muted">${esc(j.message)}</div>` : ''}
    <div class="row wrap">${running
      ? `<button class="btn small" data-action="cancelJob" data-arg="${id}">Stop</button>`
      : `${openSite}<button class="btn small" data-action="resumeJob" data-arg="${id}">Resume</button>
         <button class="btn small" data-action="jobFiles" data-arg="${id}">Files</button>
         <button class="btn small" data-action="zipJob" data-arg="${id}">ZIP</button>
         <button class="btn small" data-action="deleteJob" data-arg="${id}">Delete</button>`}</div></div>`;
}
function renderHome() {
  const s = state.sys;
  const thSub = s.temp_c != null ? `${s.temp_c}°C · ${s.thermal_status}` : `${(s.avail_mb / 1024).toFixed(1)} GB free`;
  const brSub = s.session_active ? `${s.session_active} session · ${s.render_active} render` : (s.backpressure ? 'throttled' : 'pages open');
  setHtml($('#meters'), [
    ['CPU', s.cpu + '%', 'this app'],
    ['Memory', s.app_mb + ' MB', thSub],
    ['Browser', s.tabs + '/' + s.max, brSub],
    ['Rendered', num(s.rendered), 'this session'],
  ].map(([a, b, c]) => `<div class="meter"><small>${a}</small><b>${b}</b><small>${c}</small></div>`).join(''));
  const tasksHtml = taskCards();
  setHtml($('#homeTasks'), '');
  const jobsHtml = state.jobs.map(jobCard).join('');
  setHtml($('#jobs'), (tasksHtml + jobsHtml) || '<div class="empty">No jobs yet. Add a website above and start scraping.</div>');
}
const working = () => state.scan.state === 'running' || state.bulk_state === 'running' || state.grab.state === 'running' || state.speed === 'running' || state.backup.state === 'running';
/* Work started on the Tools screens, rendered directly inside the Home Jobs panel so it never desyncs. */
function taskCards() {
  const card = (title, detail, pct, tool, stopAct, badge = 'running') => `<div class="card"><div class="title-line"><strong>${title}</strong><span class="badge ${badge}">${badge}</span></div>
    ${pct !== null ? `<div class="bar"><i style="width:${Math.max(0, Math.min(100, pct))}%"></i></div>` : ''}
    <p class="muted">${detail}</p>
    <div class="row wrap">${tool ? `<button class="btn small" data-action="openTool" data-arg="${tool}">Show</button>` : ''}${stopAct ? `<button class="btn small" data-action="${stopAct}">Stop</button>` : ''}</div></div>`;
  const b = state.bulk_now || {}, g = state.grab, out = [];
  if (g.state === 'running') {
    const pct = g.total ? Math.round(100 * g.done / g.total) : 0;
    const modeLbl = g.mode === 'fast' ? `${g.concurrency} concurrent · ${esc(g.engine_label || 'HTTP')}` : `${g.browsers}×${g.tabs} browsers`;
    out.push(card('Fast Grab', `${num(g.done)} of ${num(g.total)} pages · ${g.rate || 0} p/s · ${num(g.failed)} failed · ${modeLbl} · ${g.seconds} s`, pct, 'grab', 'grabStop'));
  }
  if (state.bulk_state === 'running') {
    const c = b.counts || {};
    const pct = b.found ? Math.round(100 * (b.found - (c.pending || 0)) / b.found) : 0;
    const bits = [`${num(b.stories)} stories`, `${num(b.found)} links`];
    if (b.speed) bits.push(`${b.speed}/s`);
    if (b.bytes) bits.push(bytes(b.bytes));
    if (b.workers) bits.push(`${b.workers} parallel`);
    if (b.render) bits.push(esc(b.render === 'fast_grab' ? 'Fast Grab' : b.render));
    if (b.no_html) bits.push('no HTML');
    out.push(card('Story extractor', `${bits.join(' · ')}${b.phase ? ' · ' + esc(b.phase) : ''}`, pct, 'stories', 'bulkStop'));
  }
  if (state.scan.state === 'running') out.push(card('Deep scan', `${esc(state.scan.site)} · ${num(state.scan.found_total)} addresses`, null, 'scan', 'stopScan'));
  if (state.speed === 'running') out.push(card('Speed test', 'Measuring CPU, RAM, thermals & max concurrency', null, 'grab', 'grabStop'));
  if (state.backup.state === 'running') out.push(card('Backup', `${esc(state.backup.step)} ${num(state.backup.done)}/${num(state.backup.total)}`, state.backup.total ? Math.round(100 * state.backup.done / state.backup.total) : 0, '', ''));
  return out.join('');
}

/* ---------- fast grab ---------- */
async function renderGrab() {
  const s = await get('/api/grab/status');
  const running = s.state === 'running';
  $('#gStop').hidden = !running;
  const isFast = s.mode === 'fast';
  const concStat = isFast
    ? `<div><b>${num(s.effective_concurrency || s.concurrency || 0)}</b><small>${esc(s.engine_label || 'HTTP')} concurrent</small></div>`
    : `<div><b>${s.browsers}×${s.tabs}</b><small>browsers × pages (${num(s.concurrency || (s.browsers * s.tabs))})</small></div>`;
  const bpHtml = s.backpressure ? `<p class="muted">Live backpressure: ${esc(s.backpressure)}</p>` : '';
  const liveFlight = running && s.in_flight ? ` · ${num(s.in_flight)} active` : '';
  setHtml($('#gSummary'), s.state === 'idle' ? '' : `<div class="card"><div class="title-line"><strong>${num(s.done)} of ${num(s.total)} pages${liveFlight}</strong><span class="badge ${esc(s.state)}">${esc(s.state)}</span></div>
    <div class="bar"><i style="width:${s.total ? Math.round(100 * s.done / s.total) : 0}%"></i></div>
    <div class="stats"><div><b>${s.seconds} s</b><small>time</small></div><div><b>${s.rate != null ? s.rate : (s.seconds ? (s.done / s.seconds).toFixed(1) : 0)}</b><small>pages/s</small></div>
    <div><b>${num(s.ok)}</b><small>saved</small></div><div><b>${num(s.failed)}</b><small>failed</small></div><div><b>${bytes(s.bytes)}</b><small>HTML</small></div>
    ${concStat}</div>
    ${bpHtml}
    ${!running && s.name ? '<button class="btn primary block" data-action="grabExport">Save or share the ZIP</button>' : ''}
    <details><summary>Last pages</summary>${(s.rows || []).slice().reverse().map(r => `<div class="list-item"><div class="url">${esc(r.url)}</div><small>${esc(r.error || `${r.status} · ${bytes(r.bytes)} · ${r.how}`)} · ${r.seconds} s</small></div>`).join('')}</details></div>`);
}

async function renderSpeed() {
  const s = await get('/api/grab/speed');
  const running = s.state === 'running';
  if (running) $('#gStop').hidden = false;
  const rowsHtml = (s.rows || []).map(r => {
    const tempTxt = r.temp_peak_c != null ? ` · ${r.temp_peak_c}°C` : '';
    const thermTxt = r.thermal_status && r.thermal_status !== 'unknown' && r.thermal_status !== 'unavailable' ? ` (${esc(r.thermal_status)})` : '';
    const cpuTxt = r.cpu_avg != null ? ` · CPU ${r.cpu_avg}%/${r.cpu_peak}%` : '';
    const ramTxt = r.ram_peak_mb ? ` · App ${r.ram_app_mb}/${r.ram_peak_mb} MB` : '';
    const latTxt = r.latency_p95_ms ? ` · p95 ${r.latency_p95_ms} ms` : '';
    return `<div class="list-item"><strong>${esc(r.label)}: ${r.rate} pages/s</strong>
      <small>${r.ok}/${r.pages} pages in ${r.seconds} s · ${r.mbps} Mbps${latTxt}</small>
      <small>${num(r.free_mb)} MB free${ramTxt}${cpuTxt}${tempTxt}${thermTxt}${r.failed ? ` · <span style="color:var(--danger)">${r.failed} failed: ${esc(r.error)}</span>` : ''}</small></div>`;
  }).join('');
  const bestParts = [];
  if (s.best_fast) bestParts.push(`HTTP: <strong>${esc(s.best_fast.label)}</strong> (${s.best_fast.rate} p/s, 0 failed)`);
  if (s.best_browser) bestParts.push(`Browser: <strong>${esc(s.best_browser.label)}</strong> (${s.best_browser.rate} p/s, 0 failed)`);
  const summary = !running && (bestParts.length || s.best_note || s.stopped_reason)
    ? `${bestParts.length ? `<p>Best zero-loss for this phone: ${bestParts.join(' · ')}</p><button class="btn primary block" data-action="speedApply">Use zero-loss settings</button>` : ''}
       ${s.best_note ? `<p class="muted">${esc(s.best_note)}</p>` : ''}
       ${s.stopped_reason ? `<p class="muted">${esc(s.stopped_reason)}</p>` : ''}` : '';
  setHtml($('#gSpeed'), s.state === 'idle' ? '' : (running ? `<p class="muted">Measuring: ${esc(s.step)} (${s.done + 1}/${s.total})</p>` : '') + rowsHtml + summary);
}

/* ---------- forms that stay filled in ---------- */
const KEPT = ['#gUrls', '#gBrowsers', '#gTabs', '#gMode', '#gEngine', '#bUrls', '#bUpto', '#bKind', '#bRender', '#bWorkers', '#bMin', '#bDelay', '#bFollow', '#bLinks', '#bSame', '#bExtract', '#bNoHtml', '#bSave'];
function keepForms() {
  for (const id of KEPT) {
    const el = $(id), saved = store.get('form' + id, null);
    if (saved !== null) { if (el.type === 'checkbox') el.checked = saved === '1'; else el.value = saved; }
  }
  linksLabel();
}
function keep(el) {
  const id = '#' + el.id;
  if (!KEPT.includes(id)) return;
  const value = el.type === 'checkbox' ? (el.checked ? '1' : '') : el.value;
  if (value.length < 200000) store.set('form' + id, value);
}
const linksLabel = () => { $('[data-action="bulkStart"]').textContent = $('#bLinks').checked ? 'Collect links only' : 'Extract stories'; };
document.addEventListener('input', ev => keep(ev.target));
document.addEventListener('change', ev => { keep(ev.target); if (ev.target.id === 'bLinks') linksLabel(); });

/* ---------- scan ---------- */
const picked = new Set();
let typesKey = '';
let dOffset = 0;
const D_LIMIT = 50;
function renderScan() {
  const s = state.scan;
  const running = s.state === 'running';
  $('#scanStop').hidden = !running;
  const has = s.state !== 'idle';
  setHtml($('#scanSummary'), has ? `<div class="card"><div class="title-line"><strong>${esc(s.site)}</strong><span class="badge ${esc(s.state)}">${esc(s.state)}</span></div>
    <p class="muted">${esc(s.message || '')}</p>
    <div class="stats"><div><b>${num(s.found_total)}</b><small>addresses</small></div><div><b>${num(s.checked)}</b><small>pages read</small></div>
    <div><b>${num(s.errors)}</b><small>errors</small></div><div><b>${Math.round(s.elapsed || 0)}s</b><small>time</small></div>
    ${s.stats && s.stats.est_total_bytes ? `<div><b>${bytes(s.stats.est_total_bytes)}</b><small>estimated size</small></div>` : ''}</div></div>` : '');
  const counts = s.counts || {};
  const key = JSON.stringify(counts);
  if (key !== typesKey) {
    typesKey = key;
    $('#scanTypes').innerHTML = Object.entries(counts).map(([k, v]) => `<label><input type="checkbox" value="${esc(k)}" ${picked.has(k) ? 'checked' : ''}>${esc(k)} · ${num(v.n)}${v.bytes ? ' · ' + bytes(v.bytes) : ''}</label>`).join('');
  }
  $('#scanResults').hidden = !(has && !running && Object.keys(counts).length);
}
async function loadDetails() {
  const q = new URLSearchParams({q: $('#dQ').value, cat: $('#dCat').value, src: $('#dSrc').value, ext: $('#dExt').value, offset: dOffset, limit: D_LIMIT});
  const d = await get('/api/scan/details?' + q);
  for (const [sel, list, label] of [['#dCat', d.filters.categories, 'All types'], ['#dSrc', d.filters.sources, 'All sources'], ['#dExt', d.filters.extensions.filter(Boolean), 'All endings']]) {
    const el = $(sel), current = el.value;
    el.innerHTML = `<option value="">${label}</option>` + list.map(v => `<option>${esc(v)}</option>`).join('');
    el.value = current;
  }
  $('#dList').innerHTML = d.items.map(i => `<div class="list-item"><div class="url">${esc(i.url)}</div><small>${esc(i.category)} · ${esc(i.source)}${i.size_bytes ? ' · ' + bytes(i.size_bytes) : ''}</small></div>`).join('') || '<div class="empty">Nothing matches.</div>';
  $('#dInfo').textContent = d.total_filtered ? `${num(dOffset + 1)}–${num(Math.min(dOffset + D_LIMIT, d.total_filtered))} of ${num(d.total_filtered)}` : '0';
  $('#dList').dataset.total = d.total_filtered;
}

/* ---------- story extractor ---------- */
let bAt = 0;
let bulkSeen = '';
let lastBulk = null;
async function renderBulk() {
  let s;
  try {
    s = await get('/api/bulk/status');
    lastBulk = s;
  } catch (e) {
    // Keep the last known active card visible on transient poll hiccups so it never vanishes mid-run.
    if (!lastBulk) return;
    s = lastBulk;
  }
  const running = s.state === 'running';
  const has = s.state && s.state !== 'idle';
  $('#bStop').hidden = !running;
  $('#bRetry').hidden = !(has && !running);
  const c = s.counts || {};
  const modeBits = [s.links_only ? 'Links only: stories are not opened' : 'Opening every story and extracting its text'];
  if (s.render === 'fast_grab') modeBits.push('Fast Grab');
  if (s.no_html) modeBits.push('HTML discarded');
  if (s.workers) modeBits.push(`${num(s.workers)} parallel`);
  $('#bExtractNow').hidden = !(has && !running && s.links_only && c.pending);
  setHtml($('#bSummary'), has ? `<div class="card"><div class="title-line"><strong>${esc(s.phase || s.state)}</strong><span class="badge ${esc(s.state)}">${esc(s.state)}</span></div>
    <p class="muted">${modeBits.join(' · ')}</p>
    <div class="bar"><i style="width:${s.found ? Math.round(100 * (s.found - (c.pending || 0)) / s.found) : 0}%"></i></div>
    <div class="stats"><div><b>${num(s.stories)}</b><small>stories</small></div><div><b>${num(s.found)}</b><small>links found</small></div>
    <div><b>${s.speed || 0}/s</b><small>speed</small></div><div><b>${num(s.pages_done)}/${num(s.pages_total)}</b><small>list pages</small></div>
    <div><b>${num(c.failed)}</b><small>failed</small></div><div><b>${num(s.words)}</b><small>words</small></div>
    <div><b>${num(s.tokens)}</b><small>tokens</small></div><div><b>${bytes(s.bytes)}</b><small>${s.no_html ? 'text size' : 'size'}</small></div></div>
    ${(s.errors || []).length ? `<details><summary>Recent problems</summary><pre>${esc(s.errors.slice(-8).map(e => typeof e === 'string' ? e : Object.values(e).join(' · ')).join('\n'))}</pre></details>` : ''}</div>` : '');
  $('#bExtractNow').textContent = `Now open these ${num(c.pending)} stories and extract text`;
  $('#bResults').hidden = !has;
  const key = `${s.state}|${s.stories}|${s.found}`;
  if (has && $('#bItemsBox').open && key !== bulkSeen) { bulkSeen = key; await loadItems(); }
}
async function loadItems() {
  const q = new URLSearchParams({status: $('#bStatus').value, q: $('#bFind').value, at: bAt});
  const d = await get('/api/bulk/items?' + q);
  $('#bList').innerHTML = d.rows.map(r => `<div class="list-item"><strong>${esc(r.title || r.url)}</strong><small class="url">${esc(r.url)}</small>
    <small>${esc(r.status)}${r.words ? ' · ' + num(r.words) + ' words' : ''}${r.author ? ' · ' + esc(r.author) : ''}${r.published ? ' · ' + esc(r.published) : ''}${r.error ? ' · ' + esc(r.error) : ''}</small></div>`).join('') || '<div class="empty">Nothing here.</div>';
  $('#bInfo').textContent = d.total ? `${num(bAt + 1)}–${num(Math.min(bAt + 50, d.total))} of ${num(d.total)}` : '0';
  $('#bList').dataset.total = d.total;
}

/* ---------- inspect ---------- */
function inspectResult(d) {
  if (!d.ok) return `<div class="card"><strong>Could not read this page</strong><p class="muted">${esc(d.error)}</p></div>`;
  window.__markdown = d.markdown;
  return `<div class="card"><h3>${esc(d.title || d.url)}</h3>
    <p class="muted">${[d.author, d.published, num(d.words) + ' words', d.reading_min + ' min read', d.browser ? 'browser' : 'HTTP', d.elapsed + 's'].filter(Boolean).map(esc).join(' · ')}</p>
    <div class="row wrap"><button class="btn small" data-action="copyMarkdown">Copy Markdown</button></div>
    <div class="preview">${markdown(d.markdown)}</div></div>`;
}

/* ---------- markdown (escaped first, so page content can never become markup) ---------- */
function inline(t) {
  return t.replace(/`([^`]+)`/g, '<code>$1</code>')
    .replace(/!\[([^\]]*)\]\(([^)\s]+)[^)]*\)/g, '[image: $1]')
    .replace(/\[([^\]]+)\]\((https?:[^)\s]+)[^)]*\)/g, '<a data-action="link" data-arg="$2">$1</a>')
    .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
    .replace(/(^|[^*\w])\*([^*\n]+)\*/g, '$1<em>$2</em>');
}
function markdown(src) {
  const lines = esc(String(src).slice(0, 120000)).split('\n');
  let out = '', list = '', i = 0;
  const endList = () => { if (list) { out += `</${list}>`; list = ''; } };
  while (i < lines.length) {
    const line = lines[i];
    let m;
    if (line.startsWith('```')) {
      endList();
      const code = [];
      for (i++; i < lines.length && !lines[i].startsWith('```'); i++) code.push(lines[i]);
      out += `<pre>${code.join('\n')}</pre>`;
    } else if ((m = line.match(/^(#{1,6})\s+(.*)/))) {
      endList();
      const n = Math.min(3, m[1].length);
      out += `<h${n}>${inline(m[2])}</h${n}>`;
    } else if (line.trim().startsWith('|')) {
      endList();
      const rows = [];
      for (; i < lines.length && lines[i].trim().startsWith('|'); i++) {
        if (!/^\s*\|[\s:|-]+\|?\s*$/.test(lines[i])) rows.push(lines[i].trim().replace(/^\||\|$/g, '').split('|'));
      }
      i--;
      out += '<table>' + rows.map((r, n) => '<tr>' + r.map(c => n ? `<td>${inline(c.trim())}</td>` : `<th>${inline(c.trim())}</th>`).join('') + '</tr>').join('') + '</table>';
    } else if ((m = line.match(/^\s*([-*+]|\d+\.)\s+(.*)/))) {
      const kind = /\d/.test(m[1]) ? 'ol' : 'ul';
      if (list !== kind) { endList(); out += `<${kind}>`; list = kind; }
      out += `<li>${inline(m[2])}</li>`;
    } else if (line.startsWith('&gt;')) {
      endList();
      out += `<blockquote>${inline(line.slice(4))}</blockquote>`;
    } else if (/^\s*(---|\*\*\*)\s*$/.test(line)) {
      endList();
      out += '<hr>';
    } else if (line.trim()) {
      endList();
      out += `<p>${inline(line)}</p>`;
    } else endList();
    i++;
  }
  endList();
  return out;
}

/* ---------- library ---------- */
let tree = {files: [], sizes: {}};
const openFolders = new Set();
const folderOf = p => { const parts = p.split('/'); return /^\d{8}$/.test(parts[0]) && parts.length > 2 ? parts[0] + '/' + parts[1] : parts.length > 1 ? parts[0] : 'files'; };
async function loadTree(force) {
  try {
    tree = await get('/api/tree' + (force ? '?force=1' : ''));
    renderTree();
  } catch (e) { toast(e.message, true); }
}
function renderTree() {
  const find = $('#libFind').value.toLowerCase();
  const groups = new Map();
  let total = 0;
  for (const f of tree.files) {
    total += tree.sizes[f] || 0;
    if (find && !f.toLowerCase().includes(find)) continue;
    const g = folderOf(f);
    if (!groups.has(g)) groups.set(g, []);
    groups.get(g).push(f);
  }
  const jobs = Object.fromEntries((state ? state.jobs : []).map(j => [j.id, j.site]));
  $('#libInfo').textContent = tree.files.length ? `${num(tree.files.length)} files · ${bytes(total)} on this phone` : '';
  $('#tree').innerHTML = [...groups].sort((a, b) => b[0].localeCompare(a[0])).map(([g, files]) => `<details class="folder" data-folder="${esc(g)}" ${find || openFolders.has(g) ? 'open' : ''}>
    <summary><span>${esc(jobs[g] ? jobs[g] + ' · ' + g : g)}</span><span class="badge">${files.length}</span></summary>
    ${files.slice(0, 400).map(f => `<button class="file" data-action="openFile" data-arg="${esc(f)}"><span>${esc(f.slice(g === 'files' ? 0 : g.length + 1))}</span><small>${f in tree.sizes ? bytes(tree.sizes[f]) : 'cloud'}</small></button>`).join('')}
    ${files.length > 400 ? `<p class="muted">${num(files.length - 400)} more: use search, or export the job as ZIP.</p>` : ''}</details>`).join('')
    || '<div class="empty">Nothing saved yet. Finished jobs and extractions appear here.</div>';
}
let view = {path: '', text: '', mode: 'rendered'};
function previewHtml() {
  const {path, text, mode} = view;
  const source = `<pre class="preview">${esc(text.slice(0, 120000))}</pre>`;
  let rendered;
  if (/\.html?$/i.test(path)) rendered = `<iframe class="preview" sandbox="" srcdoc="${esc('<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'; img-src data:">' + text)}"></iframe>`;
  else if (/\.md$/i.test(path)) rendered = `<div class="preview">${markdown(text)}</div>`;
  else if (/\.json$/i.test(path)) { try { rendered = `<pre class="preview">${esc(JSON.stringify(JSON.parse(text), null, 2))}</pre>`; } catch (e) { rendered = source; } }
  else rendered = source;
  const body = mode === 'source' ? source : mode === 'split' ? `<div class="split">${rendered}${source}</div>` : rendered;
  const seg = ['rendered', 'source', 'split'].map(m => `<button data-action="viewMode" data-arg="${m}" class="${m === mode ? 'on' : ''}">${m[0].toUpperCase() + m.slice(1)}</button>`).join('');
  return `<div class="seg">${seg}</div>${body}<div class="row wrap"><button class="btn primary small" data-action="libFile" data-arg="save">Save</button>
    <button class="btn small" data-action="libFile" data-arg="share">Share</button><button class="btn small" data-action="libFile" data-arg="open">Open with…</button>
    <button class="btn small" data-action="copyFile">Copy</button><button class="btn small" data-action="deleteFile">Delete</button></div>`;
}
async function openFile(path) {
  const name = path.split('/').pop();
  view = {path, text: '', mode: view.mode};
  if (/\.(md|txt|json|jsonl|csv|html?|xml|css|js|yaml|yml|log)$/i.test(path)) {
    view.text = (await get('/api/preview?path=' + encodeURIComponent(path))).content;
    sheet(name, previewHtml());
  } else {
    sheet(name, `<p class="muted">No preview for this type of file.</p><div class="row wrap"><button class="btn primary" data-action="libFile" data-arg="save">Save to phone</button>
      <button class="btn" data-action="libFile" data-arg="share">Share</button><button class="btn" data-action="libFile" data-arg="open">Open with…</button><button class="btn" data-action="deleteFile">Delete</button></div>`);
  }
}
function deliver(kind, f) {
  if (!native) { window.__delivered = [kind, f.name]; toast(`${kind}: ${f.name}`); return; }
  if (kind === 'save') native.save(f.file, f.name, f.mime);
  else if (kind === 'share') native.share(f.file, f.mime);
  else native.open(f.file, f.mime);
}

/* ---------- network ---------- */
const COUNTRIES = [['IN', 'India'], ['AUTO', 'Fastest anywhere'], ['US', 'United States'], ['SG', 'Singapore'], ['JP', 'Japan'], ['DE', 'Germany'], ['GB', 'United Kingdom'], ['NL', 'Netherlands'], ['FR', 'France'], ['CA', 'Canada']];
let catalog = null;
const openProviders = new Set();
const countryOptions = sel => COUNTRIES.map(([c, n]) => `<option value="${c}" ${c === sel ? 'selected' : ''}>${n}</option>`).join('');
function importForm(p) {
  const meta = `<div class="row"><input type="text" id="imp-label-${p}" placeholder="Name (optional)" class="grow"><select id="imp-country-${p}"><option value="">Country: auto</option>${countryOptions('')}</select></div>`;
  if (p === 'wireguard' || p === 'protonvpn') {
    return `<label class="field"><span>Paste a WireGuard .conf</span><textarea id="imp-${p}" rows="4" autocapitalize="off" spellcheck="false" placeholder="[Interface]&#10;PrivateKey = …"></textarea></label>
      <label class="btn small filebtn">Choose .conf file<input type="file" data-fill="imp-${p}"></label>${meta}
      <label class="check"><input type="checkbox" id="imp-save-${p}"><span>Also keep in my private Hugging Face dataset</span></label>
      <button class="btn" data-action="importCfg" data-arg="${p}">Add server</button>`;
  }
  if (p === 'proxy') {
    return `<label class="field"><span>One proxy per line. Optional: address | country | name</span><textarea id="imp-proxy" rows="3" autocapitalize="off" spellcheck="false" placeholder="http://user:pass@host:port&#10;socks5://host:port | IN | Home"></textarea></label>
      <label class="btn small filebtn">Choose a list file<input type="file" data-fill="imp-proxy"></label>${meta}<button class="btn" data-action="importCfg" data-arg="proxy">Add</button>`;
  }
  if (p === 'tailscale') {
    return `<label class="field"><span>Auth key</span><input type="password" id="imp-tailscale" placeholder="tskey-…" autocomplete="off"></label>
      <label class="field"><span>Exit node (name or 100.x address)</span><input type="text" id="imp-label-tailscale" autocapitalize="off"></label>
      <button class="btn" data-action="importCfg" data-arg="tailscale">Save</button>`;
  }
  if (p === 'vpngate') {
    return `<p class="muted">Android only lets a dedicated VPN app run OpenVPN. Pick a relay here, then open the .ovpn file with “OpenVPN for Android” or “OpenVPN Connect”.</p>
      <div class="row"><select id="vgCountry" class="grow">${countryOptions('IN')}</select><button class="btn" data-action="vgList">Browse relays</button></div><div id="vgRows"></div>`;
  }
  if (p === 'warp') return '<button class="btn small" data-action="warpReset">Make a new WARP profile next time</button>';
  return '';
}
function renderProviders() {
  if (!catalog) return;
  const current = state && state.egress;
  $('#providers').innerHTML = catalog.providers.map(p => {
    const removable = ['wireguard', 'protonvpn', 'proxy', 'tailscale'].includes(p.id);
    const servers = p.export_only ? '' : p.servers.map(s => {
      const on = current && current.enabled && current.provider === p.id && current.server_id === s.id;
      return `<div class="list-item"><div class="title-line"><div><strong>${esc(s.label)}</strong><small>${esc([s.country, s.meta].filter(Boolean).join(' · '))}</small></div>
        <div class="row">${on ? '<span class="badge connected">connected</span>' : `<button class="btn small" data-action="connect" data-arg="${p.id}|${esc(s.id)}|${esc(s.country || '')}" ${p.engine_ok ? '' : 'disabled'}>Connect</button>`}
        ${removable ? `<button class="btn small" data-action="deleteCfg" data-arg="${p.id}|${esc(s.id)}" aria-label="Remove">Remove</button>` : ''}</div></div></div>`;
    }).join('');
    const tag = p.export_only ? 'export' : !p.engine_ok ? 'not in this build' : p.ready ? 'ready' : 'needs setup';
    return `<details class="card" data-provider="${p.id}" ${openProviders.has(p.id) ? 'open' : ''}><summary><span class="title-line"><span>${esc(p.name)}</span><span class="badge ${p.ready ? 'ready' : ''}">${tag}</span></span></summary>
      <p class="muted">${esc(p.protocol)}</p>${servers}${importForm(p.id)}</details>`;
  }).join('');
  $('#bypass').textContent = 'Always direct: ' + catalog.bypass.join(', ');
}
async function loadNetwork() {
  try {
    catalog = await get('/api/egress/catalog');
    renderProviders();
  } catch (e) { toast(e.message, true); }
}
function renderNetwork() {
  const e = state.egress, t = e.telemetry || {}, live = state.live_ip || {};
  const rows = [['Status', `<span class="badge ${esc(e.state)}">${esc(e.enabled ? e.state : 'direct')}</span>`]];
  if (e.enabled) {
    rows.push(['Server', esc(`${e.provider} · ${e.server_label || ''}`)], ['Exit', esc([t.ip, t.city, t.country].filter(Boolean).join(' · ') || 'not checked')]);
    if (t.latency_ms) rows.push(['Latency', esc(t.latency_ms + ' ms')]);
    if (e.failovers) rows.push(['Automatic switches', esc(e.failovers)]);
  }
  rows.push(['IPv4', esc(live.ipv4 || '—')], ['IPv6', esc(live.ipv6 || '—')]);
  if (e.error) rows.push(['Last problem', esc(e.error)]);
  setHtml($('#netStatus'), rows.map(([k, v]) => `<div class="kv"><span class="muted">${k}</span><span>${v}</span></div>`).join('')
    + `<div class="row wrap"><button class="btn small" data-action="eg" data-arg="test">Verify IP</button><button class="btn small" data-action="ipCheck">Refresh IPv4/IPv6</button>
    ${e.enabled ? '<button class="btn small" data-action="eg" data-arg="rotate">Rotate IP</button><button class="btn small" data-action="eg" data-arg="benchmark">Benchmark</button>' : ''}
    ${e.enabled && e.provider === 'tor' ? '<button class="btn small" data-action="eg" data-arg="tor_new_circuit">New circuit</button>' : ''}
    ${e.enabled || e.state === 'error' || e.kill_switch ? '<button class="btn small primary" data-action="eg" data-arg="disconnect">Disconnect</button>' : ''}</div>`);
}

/* ---------- settings ---------- */
async function fillSettings() {
  const s = await get('/api/settings');
  $$('[data-cfg]').forEach(el => {
    const v = s.cfg[el.dataset.cfg];
    if (el.type === 'checkbox') el.checked = !!v;
    else if (document.activeElement !== el) el.value = v ?? '';
  });
  $$('[data-secret]').forEach(el => { el.value = ''; el.placeholder = s.secrets[el.dataset.secret] ? 'Saved (type to replace)' : 'Not set'; });
  $('#hfToken').placeholder = s.secrets.hf_token ? 'Saved (type to replace)' : 'hf_…';
  $('#hfKey').placeholder = s.secrets.hf_key ? 'Saved (type to replace)' : 'Not set';
  if (page === 'storage') await renderStorage();
  if (page === 'background') renderDevice();
  if (page === 'logs') {
    const d = await get('/api/diagnostics');
    $('#engines').innerHTML = Object.entries(d.engines).map(([k, v]) => `<div class="kv"><span>${esc(k)}</span><span class="muted">${v === true ? 'available' : v === false ? 'not available' : esc(v)}</span></div>`).join('');
  }
}
async function renderStorage() {
  const d = await get('/api/storage');
  $('#storageInfo').innerHTML = `<div class="stats"><div><b>${bytes(d.library_bytes)}</b><small>${num(d.library_files)} files kept here</small></div>
    <div><b>${bytes(d.free_bytes)}</b><small>free on phone</small></div></div>
    ${d.sync.state !== 'idle' ? `<p class="muted">Upload: ${esc(d.sync.state)} ${d.sync.done}/${d.sync.total} ${esc(d.sync.error)}</p>` : ''}`;
}
function renderDevice() {
  const d = native ? JSON.parse(native.deviceStatus()) : {batteryUnrestricted: false, notifications: false, model: 'Test browser', android: '—'};
  $('#deviceStatus').innerHTML = [['Phone', d.model], ['Android', d.android], ['Notifications', d.notifications ? 'allowed' : 'not allowed'], ['Battery', d.batteryUnrestricted ? 'unrestricted' : 'restricted']]
    .map(([k, v]) => `<div class="kv"><span class="muted">${k}</span><span>${esc(v)}</span></div>`).join('');
}

/* ---------- render + polling ---------- */
function render() {
  if (!state) return;
  const e = state.egress;
  const chip = $('#netchip');
  const waiting = state.cfg.challenge_ask && (state.scan.state === 'running' || state.bulk_state === 'running' || state.jobs.some(j => RUNNING.includes(j.status)));
  const cards = Object.values(state.needs_user || {}).slice(0, 3).map(url =>
    `<div class="card"><strong>A site asks for a human check</strong><p class="muted url">${esc(url)}</p>
     <p class="muted">Open it, pass the check or sign in, then tap Done. ${waiting ? 'The work continues by itself.' : 'Then resume or retry.'}</p>
     <button class="btn small primary" data-action="openSite" data-arg="${esc(url)}">Open site</button></div>`).join('');
  $$('.needs-user').forEach(el => setHtml(el, cards));
  $('#stopAll').hidden = !(working() || state.jobs.some(j => RUNNING.includes(j.status)));
  chip.className = 'netchip ' + (e.state === 'connected' ? 'on' : e.state === 'connecting' ? 'busy' : e.state === 'error' ? 'bad' : '');
  $('span', chip).textContent = e.enabled && e.state === 'connected' ? `${e.provider} ${e.country && e.country !== 'AUTO' ? '· ' + e.country : ''}` : e.state === 'connecting' ? 'Connecting…' : e.kill_switch && e.state === 'error' ? 'Blocked' : 'Direct';
  if (tab === 'home') renderHome();
  if (tab === 'tools' && tool === 'scan') renderScan();
  if (tab === 'tools' && tool === 'stories') renderBulk().catch(() => {});
  if (tab === 'tools' && tool === 'grab') renderGrab().then(renderSpeed).catch(() => {});
  if (tab === 'network') {
    renderNetwork();
    if (document.activeElement !== $('#killSwitch')) $('#killSwitch').checked = !!e.kill_switch || store.get('kill', '') === '1';
  }
  if (tab === 'settings' && page === 'logs') { const log = $('#logs'); if (setHtml(log, esc(state.logs.join('\n') || 'No activity yet.'))) log.scrollTop = log.scrollHeight; }
  if (tab === 'settings' && page === 'storage') {
    const h = state.hf;
    $('#hfStatus').textContent = h.connected ? `Connected as ${h.user}: ${h.repo}` : h.state === 'error' ? 'Error: ' + h.error : h.has_token ? 'Connecting…' : 'Not connected.';
    $('#keyStatus').textContent = h.encrypted ? 'Encryption is on.' : h.connected ? h.key_error : h.has_key ? 'Key saved.' : 'No key yet: nothing will be uploaded.';
  }
  if (tab === 'settings' && page === 'danger') {
    const k = state.backup;
    $('#backupStatus').textContent = k.state === 'running' ? `${k.step}… ${k.done}/${k.total}` : k.state === 'error' ? 'Failed: ' + k.error + ' (nothing was deleted by a failed backup)' : k.state === 'done' ? k.step : '';
  }
  if (tab === 'settings' && page === 'performance') {
    const req = (state.cfg.browsers || 1) * (state.cfg.tabs || 1);
    const procs = state.sys.processes || 1;
    const bp = state.sys.backpressure ? ` · Live backpressure: ${state.sys.backpressure}` : '';
    $('#tabInfo').textContent = `Requested pages at once: ${num(req)} (${state.cfg.browsers}×${state.cfg.tabs}) across up to ${procs} isolated browser processes.${bp}`;
  }
  $('#version').textContent = state.version;
}
let polling = false;
async function refresh() {
  if (polling) return;
  polling = true;
  try {
    state = await get('/api/state');
    render();
  } catch (e) { toast(e.message, true); } finally { polling = false; }
}
function loop() {
  const fastPoll = state && (state.grab.state === 'running' || state.speed === 'running');
  const busy = state && (fastPoll || state.scan.state === 'running' || state.bulk_state === 'running' || state.sync.state === 'running' || state.backup.state === 'running' || state.egress.state === 'connecting' || state.jobs.some(j => RUNNING.includes(j.status)));
  setTimeout(async () => { if (!document.hidden) await refresh(); loop(); }, fastPoll ? 300 : busy ? 700 : 4000);
}

/* ---------- actions ---------- */
const val = id => $(id).value.trim();
const on = id => $(id).checked;
const seg = id => $(id).dataset.value;
async function after(promise, message) { const r = await promise; if (message) toast(message); await refresh(); return r; }
async function egress(path, body, working) {
  toast(working || 'Working…');
  try {
    return await post(path, body);
  } finally {
    await refresh();
    await loadNetwork();
  }
}

const actions = {
  tab: a => showTab(a),
  back: () => window.__back(),
  closeSheet,
  link: a => native ? native.openUrl(a) : window.open(a, '_blank', 'noopener'),
  async startJob() {
    if (!val('#newSites')) throw new Error('Enter a website address');
    await after(post('/api/new', {sites: val('#newSites'), limit: +val('#newLimit'), fast: on('#newFast'), render: seg('#newRender')}), 'Job started');
  },
  cancelJob: id => after(post('/api/cancel', {id}), 'Stopping…'),
  resumeJob: id => after(post('/api/resume', {id, limit: Math.max(+val('#newLimit'), (state.jobs.find(j => j.id === id) || {}).limit || 1)}), 'Resumed'),
  jobFiles: id => { openFolders.add(id); $('#libFind').value = ''; showTab('library'); },
  zipJob(id) {
    sheet('Export ' + id, `<div class="row wrap"><button class="btn primary" data-action="zip" data-arg="clean|${esc(id)}">Clean results</button>
      <button class="btn" data-action="zip" data-arg="full|${esc(id)}">Everything, with raw files</button></div>`);
  },
  async zip(a) {
    const [scope, id] = a.split('|');
    toast('Building ZIP…');
    fileSheet(await get(`/api/export?job=${encodeURIComponent(id)}&scope=${scope}`));
  },
  deleteJob(id) {
    sheet('Delete job ' + id, `<p>The job and its files will be removed.</p><button class="btn danger-btn block" data-action="confirmDeleteJob" data-arg="${esc(id)}">Delete</button>`);
  },
  async confirmDeleteJob(id) { closeSheet(); await after(post('/api/delete', {id}), 'Deleted'); },

  async startScan() {
    picked.clear(); typesKey = ''; dOffset = 0;
    await after(post('/api/scan', {site: val('#scanSite'), pages: +val('#scanPages'), render: val('#scanRender'), same_origin_only: on('#scanSame'), deep_assets: on('#scanAssets'), use_archives: on('#scanArchives')}), 'Scan started');
  },
  stopScan: () => after(post('/api/scan_cancel'), 'Stopping…'),
  async downloadTypes() {
    await post('/api/download', {types: [...picked], limit: +val('#scanLimit'), render: val('#scanRender')});
    showTab('home');
    toast('Download started');
    await refresh();
  },
  async scanExport(fmt) { fileSheet(await get('/api/scan/export?fmt=' + fmt)); },
  dPrev: async () => { dOffset = Math.max(0, dOffset - D_LIMIT); await loadDetails(); },
  dNext: async () => { if (dOffset + D_LIMIT < +$('#dList').dataset.total) { dOffset += D_LIMIT; await loadDetails(); } },

  async bulkStart() {
    bAt = 0; bulkSeen = '';
    await after(post('/api/bulk/start', {file: imported.id, links_only: on('#bLinks'), urls: val('#bUrls'), upto: +val('#bUpto') || 0, kind: val('#bKind'), render: val('#bRender'), workers: +val('#bWorkers'), min_words: +val('#bMin'), delay: +val('#bDelay'), follow: on('#bFollow'), same_domain: on('#bSame'), extract: on('#bExtract'), no_html: on('#bNoHtml'), save_hf: on('#bSave')}), 'Extraction started');
  },
  bulkStop: () => after(post('/api/bulk/stop'), 'Stopping…'),
  bulkExtract: () => after(post('/api/bulk/extract'), 'Extracting the stories'),
  stopAll: () => after(post('/api/stop_all'), 'Stopping…'),
  openTool(name) { showTab('tools'); showTool(name); },
  async grabStart() {
    await after(post('/api/grab/start', {file: grabImported.id, urls: val('#gUrls'), browsers: +val('#gBrowsers'), tabs: +val('#gTabs'), mode: val('#gMode'), engine: val('#gEngine')}), 'Grabbing…');
  },
  grabStop: () => after(post('/api/grab/stop'), 'Stopping…'),
  speedStart: () => after(post('/api/grab/speedtest', {file: grabImported.id, urls: val('#gUrls'), engine: val('#gEngine')}), 'Measuring…'),
  async speedApply() {
    const d = await post('/api/grab/speed_apply');
    if (d.cfg.browsers != null) { $('#gBrowsers').value = d.cfg.browsers; keep($('#gBrowsers')); }
    if (d.cfg.tabs != null) { $('#gTabs').value = d.cfg.tabs; keep($('#gTabs')); }
    if (d.cfg.workers != null) { $('#bWorkers').value = d.cfg.workers; keep($('#bWorkers')); }
    toast('Saved zero-loss settings');
  },
  async grabExport() { fileSheet(await get('/api/grab/export')); },
  async grabCommand() {
    const r = await post('/api/grab/command', {line: val('#gCmd') || 'help', urls: val('#gUrls'), file: grabImported.id});
    $('#gOut').textContent = r.text;
    await refresh();
  },
  async restore() { await after(post('/api/restore'), 'Restoring…'); },
  clearImport() { if (imported.id) post('/api/upload/clear', {id: imported.id}).catch(() => {}); setImport('', '', 'bUrls'); },
  clearGrabImport() { if (grabImported.id) post('/api/upload/clear', {id: grabImported.id}).catch(() => {}); setImport('', '', 'gUrls'); },
  forceQuit() {
    sheet('Force stop', `<p>Stops every task and browser page, disconnects the network tunnel and closes the app. Work that was not saved yet is lost.</p>
      <button class="btn danger-btn block" data-action="confirmQuit">Stop everything and close</button>`);
  },
  async confirmQuit() { if (native) native.forceQuit(); else await post('/api/shutdown'); },
  async keySave() {
    const key = val('#hfKey');
    if (key.length < 8) throw new Error('Use 8 characters or more');
    await post('/api/secrets', {hf_key: key});
    $('#hfKey').value = '';
    toast('Encryption key saved');
    await fillSettings();
    await refresh();
  },
  async keyForget() { await post('/api/secrets', {hf_key: ''}); toast('Key removed: nothing will be uploaded'); await fillSettings(); await refresh(); },
  bulkRetry: () => after(post('/api/bulk/retry'), 'Resuming…'),
  async bulkExport() {
    toast('Preparing file…');
    fileSheet(await get('/api/bulk/export?fmt=' + val('#bFmt') + '&status=' + encodeURIComponent($('#bStatus').value)));
  },
  bPrev: async () => { bAt = Math.max(0, bAt - 50); await loadItems(); },
  bNext: async () => { if (bAt + 50 < +$('#bList').dataset.total) { bAt += 50; await loadItems(); } },

  async inspect() {
    $('#iResult').innerHTML = '<div class="empty">Reading page…</div>';
    try { $('#iResult').innerHTML = inspectResult(await post('/api/inspect', {url: val('#iUrl'), render: val('#iRender')})); } catch (e) { $('#iResult').innerHTML = ''; throw e; }
  },
  async sitemap() {
    $('#iResult').innerHTML = '<div class="empty">Looking for the sitemap…</div>';
    try {
      const d = await post('/api/sitemap', {site: val('#iUrl'), render: val('#iRender')});
      window.__sitemap = d.urls;
      $('#iResult').innerHTML = `<div class="card"><h3>${num(d.urls.length)} addresses</h3><p class="muted">${esc(d.error || d.route)}</p>
        ${(d.feeds || []).map(f => `<div class="list-item url">Feed: ${esc(f)}</div>`).join('')}
        <div class="row wrap"><button class="btn small" data-action="copySitemap">Copy all</button><button class="btn small" data-action="sitemapStories">Send to story extractor</button></div>
        ${d.urls.slice(0, 200).map(u => `<div class="list-item url">${esc(u)}</div>`).join('')}</div>`;
    } catch (e) { $('#iResult').innerHTML = ''; throw e; }
  },
  async capture(kind) {
    toast('Loading the page…');
    const r = await post('/api/capture', {url: val('#iUrl'), kind});
    $('#iResult').innerHTML = `<div class="card"><strong>Saved to Library</strong><p class="muted url">${esc(r.path)} · ${bytes(r.bytes)}</p><button class="btn small" data-action="openFile" data-arg="${esc(r.path)}">Open</button></div>`;
  },
  copySitemap: () => copyText((window.__sitemap || []).join('\n')),
  async openSite(url) {
    const address = url || val('#iUrl');
    if (!address) throw new Error('Enter a website address');
    const d = await post('/api/sites/open', {url: address});
    if (native) native.openSite(d.url, d.ua);
    else window.open(d.url, '_blank', 'noopener');
  },
  async forgetSites() {
    await post('/api/sites/forget');
    toast('Site sessions forgotten');
    await refresh();
  },
  sitemapStories() { setImport('', ''); $('#bUrls').value = (window.__sitemap || []).slice(0, 5000).join('\n'); showTool('stories'); },
  copyMarkdown: () => copyText(window.__markdown || ''),

  libRefresh: () => loadTree(true),
  openFile,
  viewMode(m) { view.mode = m; $('#sheetBody').innerHTML = previewHtml(); },
  copyFile: () => copyText(view.text),
  async libFile(kind) { deliver(kind, await get('/api/file?path=' + encodeURIComponent(view.path))); },
  deleteFile() { $('#sheetBody').innerHTML = `<p>Delete this file?</p><p class="url">${esc(view.path)}</p><button class="btn danger-btn block" data-action="confirmDeleteFile">Delete</button>`; },
  async confirmDeleteFile() { await post('/api/file/delete', {path: view.path}); closeSheet(); toast('Deleted'); await loadTree(true); },
  fileSave: () => deliver('save', lastFile),
  fileShare: () => deliver('share', lastFile),
  fileOpen: () => deliver('open', lastFile),

  async connect(a) {
    const [provider, server_id, country] = a.split('|');
    await egress('/api/egress/connect', {provider, server_id, country, kill_switch: on('#killSwitch')}, 'Connecting… this can take a minute');
    toast('Connected');
  },
  async smart() {
    await egress('/api/egress/smart_connect', {country: val('#smartCountry'), kill_switch: on('#killSwitch')}, 'Looking for a working route…');
    toast('Connected');
  },
  async eg(what) {
    const r = await egress('/api/egress/' + what, {}, {test: 'Checking IP…', benchmark: 'Measuring…', rotate: 'Changing IP…'}[what]);
    if (what === 'benchmark') sheet('Benchmark', `<div class="stats"><div><b>${r.ttfb_ms} ms</b><small>first byte</small></div><div><b>${r.mbps}</b><small>Mbps</small></div></div><p class="muted">${esc(r.error || '')}</p>`);
    else if (what === 'test') toast(r.ok ? `Exit IP ${r.telemetry.ip}` : 'Could not verify the IP', !r.ok);
    else toast(what === 'disconnect' ? 'Disconnected' : 'Done');
  },
  async ipCheck() { toast('Checking…'); await get('/api/network/ip'); await refresh(); },
  async importCfg(p) {
    const body = {provider: p, config: $('#imp-' + p).value, label: ($('#imp-label-' + p) || {}).value || '', country: ($('#imp-country-' + p) || {}).value || '', save_hf: !!($('#imp-save-' + p) || {}).checked};
    const r = await post('/api/egress/import', body);
    openProviders.add(p);
    toast(r.added ? `${r.added} added${r.failed ? `, ${r.failed} rejected` : ''}` : 'Saved');
    await loadNetwork();
  },
  async deleteCfg(a) {
    const [provider, server_id] = a.split('|');
    await post('/api/egress/delete', {provider, server_id});
    toast('Removed');
    await loadNetwork();
  },
  async vgList() {
    $('#vgRows').innerHTML = '<div class="empty">Fetching relays…</div>';
    try {
      const d = await get('/api/egress/vpngate?country=' + val('#vgCountry'));
      $('#vgRows').innerHTML = d.rows.slice(0, 30).map(r => `<div class="list-item"><div class="title-line"><div><strong>${esc(r.country_name)}</strong><small>${esc(r.ip)} · ${r.mbps} Mbps · ping ${esc(r.ping)}</small></div><button class="btn small" data-action="vgExport" data-arg="${esc(r.ip)}">Get .ovpn</button></div></div>`).join('') || '<div class="empty">No relays for this country right now.</div>';
    } catch (e) { $('#vgRows').innerHTML = ''; throw e; }
  },
  async vgExport(ip) { fileSheet(await get('/api/egress/vpngate/export?ip=' + encodeURIComponent(ip))); },
  async warpReset() { await post('/api/egress/warp_reset'); toast('A new profile will be created on the next connect'); },
  async bestExit() {
    const r = await post('/api/egress/best_exit', {domain: val('#bestDomain')});
    $('#bestOut').textContent = `${r.domain}: use ${r.recommended_exit} (${r.source.replace('_', ' ')})`;
  },

  async page(name) { showPage(name); },
  async browserTest() { toast('Starting…'); await post('/api/setup/browser'); toast('Browser engine is ready'); },
  async hfSave() {
    const token = val('#hfToken');
    if (!token) throw new Error('Paste your Hugging Face token first');
    toast('Connecting…');
    await post('/api/secrets', {hf_token: token});
    $('#hfToken').value = '';
    toast('Hugging Face connected');
    await fillSettings();
    await refresh();
  },
  async hfForget() { await post('/api/secrets', {hf_token: ''}); toast('Disconnected'); await fillSettings(); await refresh(); },
  async sync(mode) { await after(post('/api/storage/sync', {offload: mode === 'offload'}), 'Upload started'); await renderStorage(); },
  async saveSecrets() {
    const body = {};
    $$('[data-secret]').forEach(el => { if (el.value.trim()) body[el.dataset.secret] = el.value.trim(); });
    await post('/api/secrets', body);
    toast('Saved');
    await fillSettings();
  },
  async clearSecrets() { await post('/api/secrets', {webhook_url: '', telegram_token: '', telegram_chat: ''}); toast('Cleared'); await fillSettings(); },
  async testHook() { await post('/api/webhook/test'); toast('Test message sent'); },
  askNotify() { if (native) native.requestNotifications(); setTimeout(renderDevice, 1500); },
  askBattery() { if (native) native.requestBattery(); },
  appSettings() { if (native) native.openAppSettings(); },
  async exportLogs() { fileSheet(await get('/api/logs/export')); },
  async reset() {
    const r = await post('/api/reset', {confirm: val('#resetWord'), keep_token: on('#keepToken'), keep_key: on('#keepKey'), backup: on('#backupFirst')});
    $('#resetWord').value = '';
    if (r.background) { toast('Backing up first, then deleting…'); await refresh(); return; }
    toast('All data deleted');
    await refresh();
  }
};

/* ---------- large streaming imports (Fast Grab & Stories, no size cap) ---------- */
const imported = {id: '', name: ''};
const grabImported = {id: '', name: ''};
function setImport(id, name, target = 'bUrls') {
  const isGrab = target === 'gUrls';
  const slot = isGrab ? grabImported : imported;
  slot.id = id;
  slot.name = name;
  $(isGrab ? '#gFile' : '#bFile').hidden = !id && !name;
  $(isGrab ? '#gFileName' : '#bFileName').textContent = name;
  $(isGrab ? '#gUrls' : '#bUrls').disabled = !!id;
}
const asBase64 = blob => new Promise((done, fail) => {
  const reader = new FileReader();
  reader.onload = () => done(String(reader.result).split(',')[1] || '');
  reader.onerror = () => fail(new Error('Could not read the file'));
  reader.readAsDataURL(blob);
});
async function importFile(file, target = 'bUrls') {
  const id = Date.now().toString(36) + Math.random().toString(36).slice(2, 8);
  const step = 1048576; // 1 MB chunks keep WebView RAM flat even on 100 MB+ files
  for (let at = 0; at < file.size; at += step) {
    const pct = file.size ? Math.round(100 * at / file.size) : 100;
    setImport('', `Importing ${file.name}: ${pct}% (${bytes(at)} / ${bytes(file.size)})`, target);
    try {
      await post('/api/upload', {id, first: at === 0, data: await asBase64(file.slice(at, at + step))});
    } catch (e) { setImport('', '', target); throw e; }
  }
  $('#' + target).value = '';
  setImport(id, `${file.name} (${bytes(file.size)}) is ready`, target);
  toast('File imported (disk queue)');
}

/* ---------- events ---------- */
document.addEventListener('click', ev => {
  const segButton = ev.target.closest('.seg button, .swatches button');
  if (segButton && !segButton.dataset.action) {
    const box = segButton.parentElement;
    const v = segButton.dataset.v;
    const look = {themeSeg: 'theme', sizeSeg: 'size', densitySeg: 'density', accentSeg: 'accent'}[box.id];
    if (look) { store.set(look, v); applyAppearance(); return; }
    box.dataset.value = v;
    $$('button', box).forEach(b => b.classList.toggle('on', b === segButton));
    if (box.id === 'toolTabs') showTool(v);
    return;
  }
  const el = ev.target.closest('[data-action]');
  if (!el) { if (ev.target.id === 'sheetBack') closeSheet(); return; }
  ev.preventDefault();
  const run = actions[el.dataset.action];
  if (!run || el.disabled) return;
  const lock = el.tagName === 'BUTTON' && el.classList.contains('btn');
  if (lock) el.disabled = true;
  Promise.resolve().then(() => run(el.dataset.arg)).catch(e => toast(e.message, true)).finally(() => { if (lock) el.disabled = false; });
});

let typing = 0;
const later = fn => { clearTimeout(typing); typing = setTimeout(() => fn().catch(e => toast(e.message, true)), 300); };
document.addEventListener('input', ev => {
  const id = ev.target.id;
  if (id === 'dQ') { dOffset = 0; later(loadDetails); }
  if (id === 'bFind') { bAt = 0; later(loadItems); }
  if (id === 'libFind') renderTree();
});
document.addEventListener('change', ev => {
  const el = ev.target;
  if (el.dataset.fill && el.files && el.files[0]) {
    const file = el.files[0];
    const target = el.dataset.fill;
    el.value = '';
    // Stream large files directly to disk-backed SQLite queue for both Fast Grab and Stories (no size cap).
    if ((target === 'bUrls' || target === 'gUrls') && file.size > 200000) {
      importFile(file, target).catch(e => toast(e.message, true));
      return;
    }
    file.text().then(t => {
      $('#' + target).value = t;
      if (target === 'bUrls' || target === 'gUrls') setImport('', '', target);
      toast('File loaded');
    });
  } else if (el.dataset.cfg) {
    const value = el.type === 'checkbox' ? el.checked : el.type === 'number' ? Number(el.value) : el.value;
    post('/api/settings', {[el.dataset.cfg]: value}).then(() => fillSettings()).then(() => toast('Saved')).catch(e => toast(e.message, true));
  } else if (el.closest('#scanTypes')) {
    el.checked ? picked.add(el.value) : picked.delete(el.value);
  } else if (['dCat', 'dSrc', 'dExt'].includes(el.id)) {
    dOffset = 0; loadDetails().catch(e => toast(e.message, true));
  } else if (el.id === 'bStatus') {
    bAt = 0; loadItems().catch(e => toast(e.message, true));
  } else if (el.id === 'killSwitch') {
    store.set('kill', el.checked ? '1' : '');
    if (!el.checked && state && state.egress.kill_switch) toast('Takes effect on the next connect or after Disconnect');
  } else if (el.id === 'keepAwake') {
    store.set('awake', el.checked ? '1' : '');
    applyAppearance();
  }
});
document.addEventListener('toggle', ev => {
  const d = ev.target;
  if (d.dataset.folder) d.open ? openFolders.add(d.dataset.folder) : openFolders.delete(d.dataset.folder);
  if (d.dataset.provider) d.open ? openProviders.add(d.dataset.provider) : openProviders.delete(d.dataset.provider);
  if (d.id === 'scanDetailsBox' && d.open) loadDetails().catch(e => toast(e.message, true));
  if (d.id === 'bItemsBox' && d.open) loadItems().catch(e => toast(e.message, true));
}, true);
document.addEventListener('visibilitychange', () => { if (!document.hidden) refresh(); });

/* ---------- start ---------- */
$('#settingsMenu').innerHTML = PAGES.map(([id, name, hint]) => `<button data-action="page" data-arg="${id}" class="${id === 'danger' ? 'danger-row' : ''}"><span><b>${name}</b><small>${hint}</small></span><span class="muted">›</span></button>`).join('')
  + '<button data-action="forceQuit" class="danger-row"><span><b>Force stop and close app</b><small>End all work, browsers and connections</small></span><span class="muted">›</span></button>';
$('#smartCountry').innerHTML = countryOptions('IN');
$$('.seg[data-value]').forEach(box => $$('button', box).forEach(b => b.classList.toggle('on', b.dataset.v === box.dataset.value)));
$('#keepAwake').checked = store.get('awake', '') === '1';
showTool('scan');
applyAppearance();
refresh().then(() => {
  if (state && state.cfg) {
    $('#newRender').dataset.value = state.cfg.render_default;
    $$('#newRender button').forEach(b => b.classList.toggle('on', b.dataset.v === state.cfg.render_default));
    $('#bWorkers').value = state.cfg.workers;
    $('#bDelay').value = state.cfg.delay;
    $('#gBrowsers').value = state.cfg.browsers;
    $('#gTabs').value = state.cfg.tabs;
  }
  keepForms();
  loop();
});
