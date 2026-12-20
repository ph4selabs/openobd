'use strict';

const $ = (id) => document.getElementById(id);
const by = (selector) => [...document.querySelectorAll(selector)];
let canSend = document.querySelector('meta[name="openobd-key"]').content;
let toastTimer;
let keyRefresh = null;

// The recorder mints a new page key each time it starts. A window opened before a restart
// keeps the old key, so every call fails with 403. Re-read the key once from the console page;
// if that also fails, show a clear reload banner instead of failing silently.
async function refreshKey() {
  keyRefresh ??= (async () => {
    try {
      const page = await fetch('/', { cache: 'no-store' });
      if (!page.ok) return false;
      const html = await page.text();
      const fresh = new DOMParser().parseFromString(html, 'text/html')
        .querySelector('meta[name="openobd-key"]')?.content;
      if (!fresh || fresh === canSend || fresh.startsWith('__')) return false;
      canSend = fresh;
      return true;
    } catch { return false; }
    finally { setTimeout(() => { keyRefresh = null; }, 3000); }
  })();
  return keyRefresh;
}

async function request(path, body, retried = false) {
  const init = { headers: { 'X-OpenOBD-Key': canSend }, cache: 'no-store' };
  if (body !== undefined) {
    init.method = 'POST';
    init.headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(body);
  }
  const response = await fetch(path, init);
  let result;
  try { result = await response.json(); } catch { result = {}; }
  if ((response.status === 401 || response.status === 403) && path.startsWith('/api/')) {
    if (!retried && await refreshKey()) return request(path, body, true);
    document.getElementById('key-banner').hidden = false;
    throw new Error('This window is out of date. Reload it to reconnect.');
  }
  if (response.ok) document.getElementById('key-banner').hidden = true;
  if (!response.ok) throw new Error(result.error || response.statusText);
  return result;
}

function toast(message, error = false) {
  $('toast').textContent = message;
  $('toast').classList.toggle('error', error);
  $('toast').hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { $('toast').hidden = true; }, error ? 5600 : 3200);
}

const SEVERITY = { critical: 'critical', 'check soon': 'soon', note: 'note', normal: 'normal', unverified: 'unverified' };

// Minimal, safe Markdown renderer: builds DOM nodes with textContent only, never innerHTML.
// Supports headings, paragraphs, lists, fenced code, tables, quotes, rules and inline code/bold/italic/https links.
function inline(parent, content) {
  const pieces = /(\[[^\]]+\]\(https:\/\/[^)\s]+\)|`[^`]+`|\*\*[^*]+\*\*|(?<![\w*])\*[^*\s][^*]*\*(?![\w*])|https:\/\/[^\s<>()]+)/g;
  for (const [i, piece] of String(content).split(pieces).entries()) {
    if (!piece) continue;
    if (i % 2 === 0) parent.append(piece);
    else if (piece.startsWith('`')) parent.append(node('code', '', piece.slice(1,-1)));
    else if (piece.startsWith('**')) {
      const label = piece.slice(2,-2).replace(/:$/, '');
      const severity = SEVERITY[label.toLowerCase()];
      parent.append(severity ? node('span', `sev sev-${severity}`, label) : node('strong', '', piece.slice(2,-2)));
    }
    else if (piece.startsWith('*')) parent.append(node('em', '', piece.slice(1,-1)));
    else {
      const match = piece.match(/^\[([^\]]+)\]\((https:\/\/[^)\s]+)\)$/);
      const [title, url] = match ? [match[1], match[2]] : [piece, piece];
      const link = node('a', '', title);
      link.href = url;
      link.rel = 'noopener noreferrer';
      link.target = '_blank';
      parent.append(link);
    }
  }
  return parent;
}

function markdown(text) {
  const root = document.createDocumentFragment();
  const lines = String(text || '').replace(/\r\n?/g, '\n').split('\n');
  let list = null, listType = '', paragraph = [];
  const flush = () => {
    if (paragraph.length) root.append(inline(node('p'), paragraph.join(' ')));
    paragraph = [];
  };
  const endList = () => { list = null; listType = ''; };
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    const trimmed = line.trim();
    if (trimmed.startsWith('```')) {
      flush(); endList();
      const code = [];
      while (++i < lines.length && !lines[i].trim().startsWith('```')) code.push(lines[i]);
      root.append(append(node('pre'), node('code', '', code.join('\n'))));
      continue;
    }
    if (/^\|.*\|$/.test(trimmed) && i+1 < lines.length && /^\|?\s*:?-{2,}/.test(lines[i+1].trim())) {
      flush(); endList();
      const cells = row => row.trim().replace(/^\||\|$/g, '').split('|').map(c => c.trim());
      const head = cells(trimmed);
      const rows = [];
      i += 1;
      while (i+1 < lines.length && /^\|.*\|$/.test(lines[i+1].trim())) rows.push(cells(lines[++i]));
      const table = node('table');
      table.append(append(node('thead'), append(node('tr'), ...head.map(c => inline(node('th'), c)))));
      table.append(append(node('tbody'), ...rows.map(r => append(node('tr'), ...r.map(c => inline(node('td'), c))))));
      root.append(append(node('div', 'table-wrap'), table));
      continue;
    }
    const heading = trimmed.match(/^(#{1,4})\s+(.*)$/);
    if (heading) {
      flush(); endList();
      const level = heading[1].length === 1 ? 'h1' : heading[1].length === 2 ? 'h2' : 'h3';
      root.append(inline(node(level), heading[2]));
      continue;
    }
    if (/^(-{3,}|\*{3,}|_{3,})$/.test(trimmed)) { flush(); endList(); root.append(node('hr')); continue; }
    const bullet = line.match(/^\s*[-*•]\s+(.*)$/);
    const numbered = line.match(/^\s*\d+[.)]\s+(.*)$/);
    if (bullet || numbered) {
      flush();
      const type = bullet ? 'ul' : 'ol';
      if (!list || listType !== type) { list = node(type); listType = type; root.append(list); }
      const item = inline(node('li'), (bullet || numbered)[1]);
      const badge = item.firstChild?.classList?.contains('sev') ? item.firstChild.className.split(' ')[1] : '';
      if (badge) item.classList.add('has-sev', badge);
      list.append(item);
      continue;
    }
    if (trimmed.startsWith('>')) {
      flush(); endList();
      const quote = [trimmed.replace(/^>\s?/, '')];
      while (i+1 < lines.length && lines[i+1].trim().startsWith('>')) quote.push(lines[++i].trim().replace(/^>\s?/, ''));
      const block = node('blockquote');
      for (const part of quote.join('\n').split(/\n\s*\n/)) block.append(inline(node('p'), part.replace(/\n/g, ' ')));
      root.append(block);
      continue;
    }
    if (!trimmed) { flush(); endList(); continue; }
    endList();
    paragraph.push(trimmed);
  }
  flush();
  return root;
}

// Claude reader: every answer (Review with Claude, or text captured from the CLI) lands here as formatted HTML.
const reader = {
  entries: [],
  add(source, text, replaceKey) {
    if (!text || !text.trim()) return;
    const existing = replaceKey && this.entries.find(entry => entry.key === replaceKey);
    let fresh = false;
    if (existing) {
      if (existing.text === text) return;
      fresh = existing.text.startsWith('*Claude is reading');  // progress line replaced by the finished review
      existing.text = text; existing.time = Date.now();
    } else { this.entries.push({ key: replaceKey, source, text, time: Date.now() }); fresh = true; }
    this.entries = this.entries.slice(-20);
    this.render(fresh);
  },
  render(fresh = false) {
    const body = document.getElementById('reader-body');
    if (!this.entries.length) { body.replaceChildren(node('p', 'muted', 'No Claude output yet.')); return; }
    const nearBottom = body.scrollHeight - body.scrollTop - body.clientHeight < 60;
    body.replaceChildren(...this.entries.map(entry => append(node('article', 'reader-entry'),
      node('p', 'fine', `${entry.source} · ${new Date(entry.time).toLocaleTimeString([], { hour12: false })}`),
      markdown(entry.text))));
    // A new answer opens at its first line (the summary); streaming CLI text keeps following the end.
    if (fresh) body.scrollTop = body.lastElementChild.offsetTop - body.offsetTop;
    else if (nearBottom) body.scrollTop = body.scrollHeight;
  },
  latest() { return this.entries.at(-1)?.text || ''; },
};

window.OpenOBD = { request, toast, markdown, reader };

const model = {
  tab: 'live', selected: null, follow: true, info: null, status: {}, latest: {}, catalog: {},
  sessions: [], pin: null, scans: null, scanId: '', scanSignature: '', rawAfter: null, rawLast: null,
  modeSignature: '', offline: false, chartEnd: null, lookupPending: false,
  bluetooth: null, waitingBluetooth: false, bluetoothPosting: false,
  fixer: null, fixerOfferDismissed: '',
};

const PRESETS = {
  trims: ['Fuel trims', ['stft', 'ltft', 'stft_b2', 'ltft_b2']],
  rpm: ['Engine speed', ['rpm']],
  pressure: ['Rail gauge pressure', ['rail_gauge']],
  pressureAbsolute: ['Rail absolute pressure', ['rail_abs']],
  pressureControl: ['Rail A target / actual (6D)', ['rail_a_cmd', 'rail_a_actual']],
  map: ['Manifold / barometer', ['map', 'barometer']],
  lambda: ['Lambda feedback', ['lambda_cmd', 'lambda_i', 'lambda_v']],
  spark: ['Spark timing', ['spark']],
  temperatures: ['Temperatures', ['coolant', 'coolant_1', 'oil_temp', 'iat', 'iat_1', 'ambient']],
  throttle: ['Throttle data', ['throttle', 'throttle_rel', 'throttle_cmd']],
};
const COLORS = ['#69e2d2', '#f2c56c', '#91b4ff', '#e5a1d8', '#a7dc8b', '#ff9e9e'];
const STATUS = { idle: 'Disconnected', connecting: 'Opening adapter', waiting: 'Looking for ECU',
  logging: 'Evidence log', streaming: 'Recording', stopping: 'Saving', error: 'Connection failed' };
const ORIGIN = { external: 'Notes typed in from another tool', serial: 'Read from the car (USB)', bluetooth: 'Read from the car (Bluetooth)',
  report: 'Imported report (no longer supported)' };
const FORMAT = new Intl.DateTimeFormat(undefined, {
  month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false,
});

function node(tag, cls, content) {
  const element = document.createElement(tag);
  if (cls) element.className = cls;
  if (content !== undefined) element.textContent = content;
  return element;
}

function append(container, ...children) {
  container.append(...children);
  return container;
}

function set(id, value) {
  const element = $(id);
  if (element.textContent !== value) element.textContent = value;
}

function show(id, value) {
  $(id).hidden = !value;
}

function button(label, click, cls = 'table-action') {
  const element = node('button', cls, label);
  element.type = 'button';
  element.addEventListener('click', () => act(click));
  return element;
}

function opts(select, rows, fallback = '') {
  const old = select.value;
  const signature = JSON.stringify(rows);
  if (select.dataset.options === signature) return;
  select.dataset.options = signature;
  select.replaceChildren(...rows.map(([id, label]) => new Option(label, id)));
  const values = rows.map(([id]) => String(id));
  if (values.includes(old)) select.value = old;
  else if (values.includes(String(fallback))) select.value = fallback;
}

function stamp(time) {
  return Number.isFinite(time) ? FORMAT.format(new Date(time*1000)) : '—';
}

function display(value, unit = '') {
  if (value === null || value === undefined) return '—';
  if (typeof value !== 'number') return String(value);
  const precision = ({ '%': 1, MPa: 2, 'λ': 3, V: 2, '°': 1, ms: 2, mA: 3, 'g/s': 2, 'L/h': 2 })[unit] ?? 0;
  return value.toFixed(precision);
}

function table(heading, rows, none) {
  if (!rows.length) return node('div', 'empty muted', none);
  const result = node('table');
  const header = node('tr');
  for (const name of heading) header.append(node('th', '', name));
  result.append(append(node('thead'), header));
  const body = node('tbody');
  for (const cells of rows) {
    const row = node('tr');
    for (const value of cells) {
      const cell = node('td');
      if (value instanceof Node) cell.append(value);
      else cell.textContent = value ?? '';
      row.append(cell);
    }
    body.append(row);
  }
  return append(result, body);
}

function panel(title, child, caption) {
  const heading = append(node('div', 'panel-head'), node('h2', '', title));
  if (caption) heading.append(node('span', 'muted', caption));
  return append(node('section', 'panel'), heading, child);
}

function describe(name, detail) {
  const item = node('div', '', name);
  if (detail) item.append(node('span', 'detail', detail));
  return item;
}

async function act(fn) {
  try { await fn(); }
  catch (error) { toast(error.message || String(error), true); }
}

async function post(path, body = {}, confirmation) {
  const result = await request(path, body);
  if (confirmation) toast(confirmation);
  return result;
}

function selection() {
  return model.info?.id === model.selected ? model.info : null;
}

function isLive() {
  return model.status.running && model.status.session === model.selected;
}

function renderStatus() {
  const status = model.status;
  const manual = status.mode === 'external';
  $('capture-status').dataset.phase = status.phase || 'idle';
  set('capture-status-text', model.offline ? 'Server offline'
    : status.phase === 'idle' && manual ? 'Evidence log saved'
    : status.phase === 'streaming' && status.scan ? 'Recording + snapshot' : STATUS[status.phase] || 'Disconnected');
  set('state-message', model.offline ? 'Local evidence service unavailable.' : status.message || '');
  const session = selection();
  const external = session?.mode === 'external';
  set('mode-label', status.running && status.mode === 'external' ? 'MANUAL EVIDENCE' : 'READ ONLY');
  $('stop-capture').lastChild.textContent = manual ? 'Logging · finish' : 'Recording · stop';
  show('stop-capture', status.running);
  show('open-connect', !status.running);
  show('overview-connect', !status.running);
  show('overview-usb', !status.running);
  show('mode-notice', Boolean(external));
  show('review-recording', Boolean(session));
  $('open-note').disabled = !model.selected;
  $('open-segment').disabled = !isLive() || status.phase === 'stopping';
  $('take-scan').disabled = !isLive() || status.phase !== 'streaming' || !!status.scan;
  renderExerciseState();
  $('external-save').disabled = !model.selected;
  const modeSignature = `${session?.mode}/${isLive()}/${status.phase}`;
  if (modeSignature !== model.modeSignature) {
    model.modeSignature = modeSignature;
    $('mode-notice').replaceChildren(node('strong', '', 'Operator-entered evidence · see the session timeline in Recordings.'));
  }
  show('export-session', Boolean(model.selected));
  if (model.selected) $('export-session').href = `/api/export?id=${model.selected}`;
  renderVehicle(session);
  renderProfileWarning(session);
}

function renderProfileWarning(session) {
  const vehicle = session?.vehicle;
  const physical = session && ['bluetooth', 'serial'].includes(session.mode);
  const warnings = (vehicle?.warnings || []).filter(w => vehicle?.vin || physical);
  const mismatch = Boolean(vehicle?.profile_mismatch || vehicle?.conflicting_vins);
  const showIt = Boolean(session && mismatch && warnings.length);
  show('profile-warning', showIt);
  if (!showIt) return;
  const text = $('profile-warning-text');
  const signature = JSON.stringify([session.id, warnings, vehicle.matched_profile?.id]);
  if (text.dataset.signature === signature) return;
  text.dataset.signature = signature;
  const list = node('ul');
  for (const warning of warnings) list.append(node('li', '', warning));
  text.replaceChildren(node('strong', '', 'Vehicle profile does not match the VIN this car reported (Mode 09 PID 02).'), list,
    node('span', 'fine', 'Profile-specific references and expectations are suspended until this is resolved. Raw evidence is unaffected.'));
  const profiles = model.profiles || [];
  opts($('profile-switch'), profiles.map(p => [p.id, p.label]), vehicle.matched_profile?.id || 'auto');
}

function renderOverview(context) {
  const status = model.status;
  const external = context?.mode === 'external';
  const active = isLive();
  const failed = status.phase === 'error' && status.session === context?.id;
  set('overview-title', external ? 'External scanner evidence' : failed ? 'The vehicle did not connect'
    : active ? 'Checking vehicle connection' : 'Capture vehicle data automatically');
  set('overview-message', external
    ? 'Operator-entered measurements. See this session in Recordings.'
    : failed || active ? status.message
      : 'Connect an ELM327 to collect codes, freeze frame and live readings automatically. With the car parked, plug in with the ignition off, then switch to ON without starting.');
  show('review-overview', Boolean(context));
  show('overview-steps', !active || external);
  renderConnectionFix();
}

function renderConnectionFix() {
  const fix = model.fixer || {};
  const offer = fix.offer && !fix.running && !fix.finished;
  const reasons = {
    connect_failed: 'The adapter did not connect. Claude can try a fixed list of connection repairs (it cannot clear codes or write to the car).',
    handshake: 'The adapter handshake failed (ATZ or setup). Claude can try a fixed list of connection repairs.',
    no_pid_data: 'The adapter connected, but no live PID data came back. Claude can try a fixed list of connection repairs.',
  };
  const key = `${model.status.phase}|${fix.offer}|${model.status.session || ''}`;
  if (offer && model.fixerOfferDismissed !== key) {
    set('fix-connection-offer-text', reasons[fix.offer] || reasons.connect_failed);
    show('fix-connection-offer', true);
  } else {
    show('fix-connection-offer', false);
  }
  const showPanel = Boolean(fix.running || fix.finished || (fix.steps && fix.steps.length) || (fix.claude && fix.claude.message && offer));
  show('connection-fix-panel', showPanel);
  const claudeMsg = $('connection-fix-claude-msg');
  if (fix.claude && fix.claude.message && !fix.claude.logged_in) {
    claudeMsg.hidden = false;
    claudeMsg.textContent = fix.claude.message;
  } else {
    claudeMsg.hidden = true;
    claudeMsg.textContent = '';
  }
  set('connection-fix-status', fix.running ? 'Claude is working in the Terminal tab. You can type there mid-fix.'
    : fix.finished ? 'Repair finished.'
    : 'Claude can only use a fixed list of connection repairs in the existing CLI. You can type there at any time.');
  show('fix-connection-stop', Boolean(fix.running));
  show('fix-connection-run', !fix.running);
  const log = $('connection-fix-log');
  log.replaceChildren(...(fix.steps || []).map(step => {
    const item = node('li', step.rejected ? 'rejected' : '');
    item.append(node('div', 'fix-action', `#${step.n} · ${step.action}`));
    if (step.result) item.append(node('div', 'fix-result', step.result));
    if (step.evidence) item.append(node('div', 'fix-evidence', step.evidence));
    return item;
  }));
  const summary = $('connection-fix-summary');
  if (fix.summary) {
    summary.hidden = false;
    summary.textContent = fix.summary;
  } else {
    summary.hidden = true;
    summary.textContent = '';
  }
}

async function refreshConnectionFix() {
  try {
    model.fixer = await request('/api/connection-fix');
  } catch {
    return;
  }
  renderConnectionFix();
}

async function startConnectionFix() {
  model.fixerOfferDismissed = `${model.status.phase}|${(model.fixer || {}).offer}|${model.status.session || ''}`;
  show('fix-connection-offer', false);
  show('connection-fix-panel', true);
  try {
    model.fixer = await post('/api/connection-fix/start', {}, '');
  } catch (error) {
    set('connection-fix-status', error.message || String(error));
    const claudeMsg = $('connection-fix-claude-msg');
    claudeMsg.hidden = false;
    claudeMsg.textContent = error.message || String(error);
    return;
  }
  renderConnectionFix();
  if ((model.fixer.claude && model.fixer.claude.message && !model.fixer.claude.logged_in) || model.fixer.error) {
    const claudeMsg = $('connection-fix-claude-msg');
    claudeMsg.hidden = false;
    claudeMsg.textContent = model.fixer.error || (model.fixer.claude && model.fixer.claude.message) || '';
  }
  // Always open the existing CLI tab so the operator can type (or see why the CLI is unavailable).
  if ($('assistant') && $('assistant').hidden) $('toggle-assistant')?.click();
  window.OpenOBD.assistantView?.('terminal');
  try {
    if (!window.OpenOBD.terminal) throw new Error('The Claude CLI console is not available on this page.');
    await window.OpenOBD.terminal.ensureStarted();
    if (model.fixer.prompt) await window.OpenOBD.terminal.typeText(model.fixer.prompt);
  } catch (error) {
    const claudeMsg = $('connection-fix-claude-msg');
    claudeMsg.hidden = false;
    if (!claudeMsg.textContent) claudeMsg.textContent = error.message || String(error);
  }
}

function renderVehicle(session) {
  const vehicle = session?.vehicle;
  const details = vehicle?.details || {};
  const match = [details.year, details.make, details.model, details.engine || (details.liters && `${details.liters} L`)]
    .filter(Boolean).join(' ');
  const profile = vehicle?.profile?.id !== 'auto' ? session?.profile : null;
  set('profile-label', match || profile || (vehicle?.make_hint ? `${vehicle.make_hint} · VIN prefix match`
    : ['external','report'].includes(session?.mode) ? 'Not identified by the PC' : 'Automatic · standard OBD-II'));
  const detection = session?.discovery;
  const responders = Object.entries(detection?.responders || {});
  const found = responders.length;
  const link = detection ? `ISO 15765-4 ${detection.can_bits}-bit · ECU ${detection.engine_ecu}` : '';
  const profileName = session?.profile && session.profile !== profile ? `Profile: ${session.profile}` : '';
  set('identity-caption', profileName || (link ? `${link}${found ? ` · ${found} responder${found === 1 ? '' : 's'}` : ''}` : ''));
  $('vehicle-pill').title = link ? `${link}${found ? ` · ${found} responder${found === 1 ? '' : 's'}` : ''} · open Vehicle & profiles` : 'Open Vehicle & profiles';
  show('vehicle-panel', Boolean(session && ['bluetooth','serial'].includes(session.mode)));
  $('lookup-vin').disabled = !vehicle?.vin || model.lookupPending;
  set('lookup-vin', model.lookupPending ? 'Looking up…' : 'Identify model from VIN');
  const reference = vehicle?.matched_profile?.reference ||
    (!vehicle?.profile_mismatch && !vehicle?.conflicting_vins ? vehicle?.profile?.reference : null);
  show('vehicle-reference', Boolean(reference));
  $('vehicle-reference').dataset.topic = reference || '';
  const scanning = isLive() && (!session?.scans?.length || session.scans[0].status === 'collecting');
  set('vehicle-result', vehicle?.conflicting_vins ? 'ECUs reported different VINs'
    : vehicle?.vin ? `ECU VIN recorded · ends in ${vehicle.vin.slice(-6)}`
      : scanning ? 'Waiting for ECU VIN' : 'No ECU VIN recorded');
  set('vehicle-source', vehicle?.profile_mismatch ? 'The ECU identity conflicts with the selected profile. Review before applying service information.'
    : details.source || (vehicle?.vin ? 'Identification sends a masked VIN pattern to NHTSA, without the serial sequence.'
      : 'A VIN may be unavailable through this adapter or ECU. Standard diagnostics can still be captured.'));
  show('vehicle-support', found > 0);
  const identified = [details.year, details.make, details.model].filter(Boolean).join(' ');
  $('vehicle-kpis').replaceChildren(
    kpi('Vehicle', identified || (vehicle?.make_hint || 'Not identified'), identified ? (details.engine || (details.liters ? `${details.liters} L` : 'from the VIN, via NHTSA')) : 'run "Identify model from VIN"', identified ? '' : 'na'),
    kpi('VIN', vehicle?.vin ? `…${vehicle.vin.slice(-6)}` : 'None read', vehicle?.conflicting_vins ? 'ECUs disagree' : vehicle?.vin ? 'last 6 characters, read from the ECU' : 'the ECU did not report one', vehicle?.vin ? '' : 'na'),
    kpi('Profile', vehicle?.matched_profile ? 'Matched' : vehicle?.profile_mismatch ? 'Mismatch' : 'Not matched',
      vehicle?.matched_profile ? vehicle.matched_profile.label : vehicle?.profile_mismatch ? 'selected profile disagrees with the VIN' : 'general causes only on Codes', vehicle?.matched_profile ? 'good' : vehicle?.profile_mismatch ? 'warn' : 'na'),
    kpi('Modules answering', found ? String(found) : '—', found ? Object.keys(detection.responders).join(' · ') : 'none recorded yet', found ? '' : 'na'));
  $('vehicle-responders').replaceChildren(table(['ECU', 'Likely role', 'Advertised Mode 01 PIDs'], responders.map(([ecu, pids]) => [
    node('span', 'mono', ecu + (ecu === detection.engine_ecu ? ' · dashboard' : '')),
    ecuRole(ecu),
    describe(`${pids.length} PIDs`, pids.map(pid => pid.toString(16).toUpperCase().padStart(2, '0')).join(' ')),
  ]), 'No responders recorded.'));
}

const ECU_ROLES = { '7E8': 'Engine control module (PCM/ECM)', '7E9': 'Transmission control module (TCM)',
  '7EA': 'ECU #3 · role varies by vehicle', '7EB': 'ECU #4 · role varies by vehicle',
  '18DAF110': 'Engine control module (PCM/ECM), 29-bit', '18DAF118': 'Transmission control module (TCM), 29-bit' };

// Vehicle-specific wording (for example CVT) is used only when the VIN matched a profile that states it.
function appliedProfile() {
  const vehicle = selection()?.vehicle;
  if (!vehicle || vehicle.conflicting_vins) return null;
  return vehicle.matched_profile || null;
}

function ecuRole(ecu) {
  const profile = appliedProfile();
  const transmission = profile?.transmission;
  if (transmission && (ecu === '7E9' || ecu === '18DAF118')) {
    const suffix = (ECU_ROLES[ecu] || '').endsWith('29-bit') ? ', 29-bit' : '';
    return `Transmission control module (TCM/${transmission})${suffix}`;
  }
  return ECU_ROLES[ecu] || 'Responder role unknown';
}

function advertisedPid(signal) {
  const ids = selection()?.discovery?.pids || (isLive() ? model.status.advertised : []) || [];
  return ids.includes(parseInt(signal?.pid, 16));
}

function fresh(key) {
  const reading = model.latest[key];
  if (!reading) return null;
  if (isLive() && (model.offline || model.status.phase === 'waiting' ||
      model.status.now-reading.ts > Math.max(7, (model.catalog[key]?.interval || 1)*3))) return null;
  return reading;
}

function readState(key) {
  const current = model.latest[key];
  if (current) return isLive() ? fresh(key) ? `ECU ${current.ecu}` : 'Stale · last reading' : 'Recorded';
  const channel = model.catalog[key];
  if (selection()?.mode === 'external') return 'External evidence only';
  const supported = advertisedPid(channel);
  const polled = selection()?.discovery?.polled_pids;
  if (!isLive()) return model.selected ? 'Not recorded' : 'No capture';
  if (supported && polled && !polled.includes(parseInt(channel?.pid, 16))) return 'Advertised · outside polling scope';
  if (model.status.advertised?.length && !supported) return 'Not advertised by ECU';
  return 'Awaiting sample';
}

function presentValue(key) {
  const reading = model.latest[key], unit = model.catalog[key]?.unit || '';
  return reading ? `${display(reading.value, unit)}${unit ? ` ${unit}` : ''}` : '—';
}

function plotSignal(key) {
  return act(async () => {
    model.pin = key;
    await tab('live');
    $('trend-title').scrollIntoView({ block: 'nearest' });
  });
}

function renderKpis() {
  const pressure = ['rail_gauge', 'rail_a_actual', 'rail_abs'].find(key => model.latest[key]) || 'rail_gauge';
  const coolant = model.latest.coolant_1 && !model.latest.coolant ? 'coolant_1' : 'coolant';
  const heads = [['rpm', 'Engine speed'], [coolant, 'Coolant'], [pressure, 'Fuel rail pressure'],
    ['spark', 'Spark advance'], ['load', 'Engine load'], ['maf', 'Mass air flow'], ['map', 'Manifold pressure'],
    ['volts', 'Module voltage']].filter(([key]) => model.catalog[key]);
  // Only readings this recording actually has become tiles; the rest are named in one line, not shown as empty boxes.
  const have = heads.filter(([key]) => model.latest[key]);
  const missing = heads.filter(([key]) => !model.latest[key]).map(([, label]) => label);
  $('kpis').replaceChildren(...have.map(([key, label]) => {
    const channel = model.catalog[key];
    const tile = button('', () => plotSignal(key), 'kpi kpi-button');
    tile.title = 'Plot this reading';
    const val = node('span', 'v', display(model.latest[key]?.value, channel?.unit));
    if (channel?.unit) val.append(node('small', '', ` ${channel.unit}`));
    const state = readState(key);
    return append(tile, node('span', 'k', label), val, node('span', 's', state === 'Recorded' ? 'latest sample' : state));
  }));
  set('kpis-missing', missing.length ? `Not in this recording: ${missing.join(', ').toLowerCase()}.` : '');
}

function gauge(key) {
  const reading = fresh(key);
  const value = reading?.value;
  const available = typeof value === 'number';
  const clamped = available && (value < -25 || value > 25);
  const title = model.catalog[key].title + (key.endsWith('_b2') ? '' : ', Bank 1');
  const label = available ? `${value > 0 ? '+' : ''}${value.toFixed(1)}%` : '—';
  const bar = node('div', 'trim-bar');
  bar.setAttribute('role', 'img');
  bar.setAttribute('aria-label', `${title}: ${label}. Scale −25% to +25%.`);
  if (available) {
    const needle = node('span', 'trim-needle');
    needle.style.left = `${(Math.max(-25, Math.min(25, value))+25)*2}%`;
    bar.append(needle);
  }
  const meaning = !available ? '' : Math.abs(value) < 1 ? 'about neutral'
    : value > 0 ? 'ECU is adding fuel (it sees lean)' : 'ECU is removing fuel (it sees rich)';
  const row = append(node('div', 'trim-row'), node('h3', '', title),
    node('span', `trim-value${Math.abs(value) > 10 ? ' out' : ''}`, label), bar,
    append(node('div', 'trim-scale'), node('span', '', '−25% removing fuel'), node('span', '', '0'), node('span', '', '+25% adding fuel')));
  if (meaning) row.append(node('div', 'fine', meaning));
  if (!available && model.latest[key]) row.append(node('div', 'fine', `Stale · last reading ${presentValue(key)}`));
  if (clamped) row.append(node('div', 'fine', 'Beyond displayed scale'));
  return row;
}

function renderTrims() {
  const bank2 = ['stft_b2','ltft_b2'].filter(key => advertisedPid(model.catalog[key]) || model.latest[key]);
  $('gauges').replaceChildren(gauge('stft'), gauge('ltft'), ...bank2.map(gauge));
  const loop = fresh('fuel_status')?.value;
  const temp = (fresh('coolant') || fresh('coolant_1'))?.value;
  set('fuel-mode', loop || 'Fuel system unavailable');
  const context = loop === 'Closed loop · oxygen feedback' ?
    (temp >= 75 ? 'Feedback active and coolant warm; compare at matched load and RPM.'
      : 'Feedback active; coolant is cold or unavailable.') :
    'Interpret only with verified closed-loop feedback, stable RPM/load and appropriate temperature.';
  set('trim-context', `Reference bands: green within ±5%, yellow 5–10%, red beyond ±10%. These are diagnostic guides, not manufacturer limits. ${context}`);
}

function renderSignals() {
  const group = $('signal-group').value, search = $('signal-search').value.trim().toLowerCase();
  const session = selection();
  const hideUnreported = ['bluetooth','serial'].includes(session?.mode) &&
    session?.discovery?.pids?.length && !$('signal-catalog').checked;
  const list = Object.values(model.catalog).filter(signal =>
    (group === 'All groups' || group === signal.group) &&
    (!hideUnreported || advertisedPid(signal) || model.latest[signal.key]) &&
    (!search || `${signal.title} ${signal.group} ${signal.pid || ''}`.toLowerCase().includes(search))
  );
  const rows = list.map(signal => {
    const description = append(node('div'), button(signal.title, () => plotSignal(signal.key)));
    if (signal.note) description.append(node('span', 'detail', signal.note));
    return [description, node('span', 'mono nowrap', presentValue(signal.key)),
      describe(readState(signal.key), signal.pid ? `Mode 01 · PID ${signal.pid}` : signal.origin)];
  });
  $('signals').replaceChildren(table(['Parameter', 'Reading', 'Source / status'], rows, 'No channels match.'));
}

function svg(tag, attributes = {}, content = '') {
  const element = document.createElementNS('http://www.w3.org/2000/svg', tag);
  for (const [name, value] of Object.entries(attributes)) element.setAttribute(name, value);
  if (content) element.textContent = content;
  return element;
}

const chartDrawings = new Map();
const chartObserver = typeof ResizeObserver === 'function' ? new ResizeObserver(entries => {
  for (const {target} of entries) {
    const chart = chartDrawings.get(target);
    if (chart && target.clientWidth && chart.containerWidth !== target.clientWidth) {
      drawChart(target, chart.series, chart.start, chart.finish, chart.empty);
    }
  }
}) : null;

function drawChart(target, series, start, finish, empty) {
  const containerWidth = target.clientWidth;
  if (!chartDrawings.has(target)) chartObserver?.observe(target);
  chartDrawings.set(target, {containerWidth, series, start, finish, empty});
  const populated = series.filter(line => line.points.length);
  if (!populated.length) {
    target.replaceChildren(node('div', 'chart-empty', empty));
    return;
  }
  const values = populated.flatMap(line => line.points.map(point => point[1]));
  const bottom = Math.min(...values), top = Math.max(...values);
  const spread = top-bottom || Math.max(Math.abs(top)*.12, .08);
  const min = bottom-spread*.18, max = top+spread*.18;
  const window = Math.max(1, finish-start);
  const width = Math.max(240, containerWidth-24), height = 198;
  const left = 60, right = width-12, graphTop = 12, graphBottom = height-27;
  const intervals = width < 500 ? 3 : 4;
  const x = (t) => left + (t-start)/window*(right-left);
  const y = (value) => graphBottom - (value-min)/(max-min)*(graphBottom-graphTop);
  const plot = svg('svg', { viewBox: `0 0 ${width} ${height}`, role: 'img', 'aria-label': 'Recorded signal trends' });
  for (let mark=0; mark<=intervals; mark++) {
    const value = min+(max-min)*mark/intervals, py = y(value);
    plot.append(svg('line', { x1: left, x2: right, y1: py, y2: py, class: 'grid' }));
    plot.append(svg('text', { x: left-6, y: py+4, 'text-anchor': 'end' }, display(value, series[0].unit)));
    const t = start + window*mark/intervals, px = x(t);
    plot.append(svg('line', { x1: px, x2: px, y1: graphTop, y2: graphBottom, class: 'grid' }));
    plot.append(svg('text', { x: px, y: height-9, 'text-anchor': mark === intervals ? 'end' : 'middle' }, `${t.toFixed(0)}s`));
  }
  for (const line of populated) {
    let last = null;
    const points = [];
    let path = '';
    const gap = Math.max(3, line.interval*4, window/70);
    for (const point of line.points) {
      const px = x(point[0]), py = y(point[1]);
      const breaks = !last || point[3] !== last[3] || point[0]-last[0] > gap;
      path += `${breaks ? 'M' : 'L'}${px.toFixed(2)},${py.toFixed(2)} `;
      if (breaks) points.push(svg('circle', { cx: px, cy: py, r: 2, fill: line.color }));
      last = point;
    }
    plot.append(svg('path', { d: path, fill: 'none', stroke: line.color, 'stroke-width': 2,
      'stroke-dasharray': line.dashed ? '5 4' : 'none', 'vector-effect': 'non-scaling-stroke' }), ...points);
  }
  const legend = node('div', 'chart-legend');
  for (const line of series) {
    const item = node('span', '', `${line.label}${line.points.length ? '' : ' · unavailable'}`);
    item.style.setProperty('--series', line.color);
    legend.append(item);
  }
  const readout = node('div', 'chart-readout', 'Hover to inspect sample time, value and exchange ID.');
  const marker = svg('line', { y1: graphTop, y2: graphBottom, stroke: '#d6e3f6', 'stroke-dasharray': '3 3',
    visibility: 'hidden' });
  plot.append(marker);
  plot.addEventListener('pointermove', event => {
    const bounds = plot.getBoundingClientRect();
    const px = Math.min(right, Math.max(left, (event.clientX-bounds.left)*width/bounds.width));
    const t = start+(px-left)/(right-left)*window;
    marker.setAttribute('visibility', 'visible');
    marker.setAttribute('x1', px);
    marker.setAttribute('x2', px);
    const hits = populated.map(line => {
      const point = line.points.reduce((best, current) =>
        Math.abs(current[0]-t) < Math.abs(best[0]-t) ? current : best);
      return `${line.label}: ${display(point[1], line.unit)} ${line.unit} @ ${point[0].toFixed(1)}s (#${point[2]})`;
    });
    readout.textContent = hits.join(' · ');
  });
  plot.addEventListener('pointerleave', () => marker.setAttribute('visibility', 'hidden'));
  target.replaceChildren(append(node('div', 'chart'), plot, legend, readout));
}

function line(key, points, index, label, dashed = false) {
  const signal = model.catalog[key];
  return { points, label: label || signal.title, unit: signal.unit, interval: signal.interval,
    color: COLORS[index % COLORS.length], dashed };
}

async function renderLive() {
  const id = model.selected;
  const context = selection();
  const segment = context?.segments.at(-1);
  const external = context?.mode === 'external';
  set('live-title', external ? 'Instrument notes' : 'Dashboard');
  set('live-caption', context ? `#${context.id} ${context.name} · ${segment?.name || 'Capture'} · ${external
      ? 'External tool' : 'Engine ECU '+(context.engine_ecu || 'undiscovered')}`
    : 'Live readings, fuel trims and recorded evidence');
  const haveTelemetry = Boolean(segment && context.discovery);
  show('live-tools', Boolean(context));
  show('connection-overview', !haveTelemetry);
  show('live-data', haveTelemetry);
  show('review-live', haveTelemetry);
  if (!haveTelemetry) {
    model.latest = {};
    renderOverview(context);
    return;
  }
  const presetChoices = Object.entries(PRESETS).map(([key,p]) => [key,p[0]]);
  if (model.pin) presetChoices.push(['pinned', model.catalog[model.pin].title]);
  opts($('preset'), presetChoices, 'trims');
  if (model.pin) $('preset').value = 'pinned';
  const selectionKey = $('preset').value;
  const keys = model.pin ? [model.pin] : PRESETS[selectionKey][1].filter(k =>
    (!k.endsWith('_b2') || advertisedPid(model.catalog[k]) || model.latest[k]));
  const window = Number($('window').value);
  const end = model.chartEnd;
  const elapsed = Math.max(0, Math.floor((context.ended || model.status.now)-context.started));
  show('chart-position', elapsed > 0);
  $('chart-scrubber').max = elapsed;
  $('chart-scrubber').value = end ?? elapsed;
  set('chart-offset', end === null ? '· latest' : `· +${end}s`);
  $('chart-follow').disabled = end === null;
  const range = end === null ? `seconds=${window}` : `start=${Math.max(0, end-window)}&end=${end}`;
  const [snapshot, trend] = await Promise.all([
    request(`/api/latest?session=${id}&segment=${segment.id}`),
    request(`/api/series?session=${id}&keys=${keys.join(',')}&${range}`),
  ]);
  if (id !== model.selected || model.tab !== 'live' || selectionKey !== $('preset').value || end !== model.chartEnd) return;
  model.latest = snapshot;
  renderKpis();
  renderTrims();
  renderSignals();
  drawChart($('chart'), keys.map((key,i) => line(key, trend.series[key], i)), trend.start, trend.end,
    'No samples in this time window for the selected channels.');
}

const READINESS_HELP = {
  since_clear: 'Since codes were last cleared (Mode 01 PID 01). Clearing codes or disconnecting the battery resets every monitor to "not complete"; each one completes by itself once the ECU sees its enabling conditions (warm engine, steady cruise, decel, cool-down and so on). Several drive cycles may be needed.',
  this_cycle: 'This drive cycle only (Mode 01 PID 41). Most monitors need real driving, so "not complete this drive cycle" after a short idle capture is normal and is not a fault.',
};
const MONITOR_NOTES = {
  'EGR and/or VVT': 'Newer SAE J1979 labels this bit "EGR and/or VVT system". On many gasoline engines it is the VVT/cam-phasing monitor.',
  'EGR/VVT': 'Newer SAE J1979 labels this bit "EGR and/or VVT system". On many gasoline engines it is the VVT/cam-phasing monitor.',
  Misfire: 'Continuous while the engine runs.', 'Fuel system': 'Continuous in closed loop.',
  'Comprehensive components': 'Continuous sensor/actuator circuit checks.',
  Catalyst: 'Usually needs a warm engine and a steady cruise.', 'Oxygen sensor': 'Usually needs steady cruise and decel.',
  'Oxygen sensor heater': 'Usually completes soon after a cold start.', EVAP: 'Often needs a cold soak and a specific fuel level.',
};
const MIDS = { 0x01: 'O2 sensor B1S1', 0x02: 'O2 sensor B1S2', 0x21: 'Catalyst B1', 0x31: 'EGR B1', 0x35: 'VVT B1',
  0x39: 'EVAP 0.150"', 0x3A: 'EVAP 0.090"', 0x3B: 'EVAP 0.040"', 0x3C: 'EVAP 0.020"', 0x3D: 'Purge flow',
  0x41: 'O2 heater B1S1', 0x42: 'O2 heater B1S2', 0x81: 'Fuel system B1', 0xA1: 'Misfire · all cylinders',
  0x03: 'O2 sensor B1S3', 0x05: 'O2 sensor B2S1', 0x06: 'O2 sensor B2S2', 0x22: 'Catalyst B2', 0x32: 'EGR B2',
  0x36: 'VVT B2', 0x45: 'O2 heater B2S1', 0x46: 'O2 heater B2S2', 0x82: 'Fuel system B2' };
const midName = mid => {
  const n = parseInt(mid, 16);
  if (n >= 0xA2 && n <= 0xAD) return `Misfire · cylinder ${n-0xA1}`;
  return MIDS[n] || `MID ${mid}`;
};
const monitorLabel = name => name === 'EGR/VVT' ? 'EGR and/or VVT' : name;

const STATUS_TAG = { Confirmed: 'tag bad', Pending: 'tag warn', Permanent: 'tag bad' };

function sourceLink(source) {
  const link = node('a', '', source.title);
  link.href = source.url; link.target = '_blank'; link.rel = 'noopener noreferrer';
  return append(node('li'), link, node('span', 'detail', `${source.publisher} · ${source.kind}`));
}

// One card per stored code: raw code, plain meaning, ranked likely causes, what to check first, sources.
function codeCard(row, openFrame, ecuCell) {
  const like = row.likely || { tier: 'none' };
  const card = node('article', `card code-card tier-${like.tier}`);
  const meaning = row.meaning || (row.scope === 'Manufacturer-specific' ? 'Manufacturer-specific code' : 'Meaning unknown');
  card.append(append(node('div', 'code-head'),
    node('span', 'code-badge', row.code),
    append(node('div', 'code-title'), node('h3', '', meaning),
      node('span', 'fine', row.known ? `${row.system} · ${row.scope}` : row.note)),
    append(node('div', 'code-tags'), node('span', STATUS_TAG[row.status] || 'tag', row.status),
      node('span', 'tag', `Module ${row.ecu}`), row.exchange ? openFrame(row) : node('span'))));
  card.append(node('p', 'fine', row.status_meaning));
  if (like.tier === 'none') { card.append(node('p', 'callout-line', like.note)); return card; }
  const index = id => like.sources.findIndex(s => s.id === id) + 1;
  const vehicle = like.tier === 'vehicle';
  card.append(append(node('div', 'tier-line'),
    node('span', vehicle ? 'tag ok' : 'tag warn', vehicle ? `Matched to your vehicle · ${like.vehicle}` : 'General causes · not specific to your vehicle'),
    node('span', 'fine', vehicle ? 'The VIN matched this vehicle profile.' : like.generic_reason || '')));
  const causes = append(node('ol', 'causes'), ...like.causes.map(cause =>
    append(node('li'), document.createTextNode(cause.text + ' '), node('sup', 'src-ref', `[${index(cause.src)}]`))));
  const checks = append(node('ol', 'checks'), ...like.check.map(step => node('li', '', step)));
  card.append(append(node('div', 'cause-grid'),
    append(node('section'), node('h4', '', 'Likely causes, in the order the source lists or tests them'), causes),
    append(node('section'), node('h4', '', 'What to check first'), checks)));
  if (like.note) card.append(node('p', 'fine', like.note));
  const src = node('details', 'raw-detail');
  src.append(node('summary', '', `Sources (${like.sources.length})`),
    append(node('ol', 'sources'), ...like.sources.map(sourceLink)));
  card.append(src);
  return card;
}

function attentionCard(notes, heading) {
  const list = append(node('ul', 'attn'), ...notes.map(n => append(node('li', n.level),
    node('strong', '', n.title), node('span', '', n.detail))));
  return append(node('section', 'card attn-card'), append(node('div', 'card-head'), node('h2', '', heading)), list);
}

async function renderFaults(force = false) {
  const id = model.selected;
  const scans = selection()?.scans || [];
  const options = [['', 'Latest snapshot'], ...scans.map(s =>
    [s.id, `#${s.id} · ${stamp(s.started)} · ${s.status}`])];
  opts($('scan-select'), options);
  const scanId = $('scan-select').value;
  const signature = `${id}/${scanId}/${scans[0]?.id}/${scans[0]?.status}/${scans[0]?.status === 'collecting' ? Math.floor(Date.now()/3000) : ''}`;
  if (!force && signature === model.scanSignature) return;
  model.scanSignature = signature;
  const result = id ? await request(`/api/scan?session=${id}${scanId ? `&scan=${scanId}` : ''}`) : null;
  if (id !== model.selected || model.tab !== 'faults') return;
  set('scan-time', result ? `Snapshot #${result.id} · ${stamp(result.started)} · ${result.status}${result.reference_profile ? ` · matched to ${result.reference_profile}` : ''}`
    : 'No capture snapshot yet');
  const elements = [];
  const items = result?.items || [];
  const rows = (...kinds) => items.filter(item => kinds.includes(item.kind));
  const openFrame = (item) => button(`#${item.exchange}`, () => inspect(item.exchange), 'table-action mono');
  const ecuCell = ecu => describe(ecu, ecuRole(ecu));
  const fold = (title, summary, child, open = false) => {
    const box = node('details', 'card fold');
    box.open = open;
    box.append(append(node('summary'), node('span', 'fold-title', title), node('span', 'hint', summary)),
      append(node('div', 'table-wrap'), child));
    return box;
  };

  // Trouble codes: one clear line when every check is empty; a card per code otherwise.
  const raw = result?.codes || [];
  const present = raw.filter(row => row.code);
  const empty = raw.filter(row => !row.code);
  const order = { Confirmed: 0, Pending: 1, Permanent: 2 };
  const EMPTY_REPLY = { Confirmed: '43 00', Pending: '47 00', Permanent: '4A 00' };
  const andList = words => words.length <= 1 ? (words[0] || '') : words.length === 2
    ? `${words[0]} and ${words[1]}` : `${words.slice(0, -1).join(', ')} and ${words.at(-1)}`;
  const unique = (rows, key) => [...new Set(rows.map(row => row[key]).filter(v => v !== undefined && v !== null))];
  const groupEmpty = rows => ['Confirmed', 'Pending', 'Permanent'].map(status => {
    const group = rows.filter(row => row.status === status);
    return group.length ? { status, ecus: unique(group, 'ecu'), exchanges: unique(group, 'exchange'),
      reply: EMPTY_REPLY[status], rows: group } : null;
  }).filter(Boolean);
  const rawDetails = (label, groups) => {
    if (!groups.length) return node('div');
    const body = table(['Check', 'Modules', 'Empty reply', 'Exchange'], groups.map(item => [
      item.status,
      describe(item.ecus.join(', '), item.ecus.map(e => ecuRole(e)).join(' · ')),
      node('span', 'mono', item.reply),
      append(node('span'), ...item.rows.filter((r, i, all) => all.findIndex(o => o.exchange === r.exchange) === i)
        .map(r => r.exchange ? openFrame(r) : node('span'))),
    ]), '');
    const box = node('details', 'raw-detail');
    box.append(node('summary', '', label), append(node('div', 'table-wrap'), body));
    return box;
  };

  // Headline tiles, all from this snapshot.
  const tiles = [];
  for (const status of ['Confirmed', 'Pending', 'Permanent']) {
    const found = present.filter(c => c.status === status);
    const checked = raw.filter(c => c.status === status);
    tiles.push(!checked.length ? kpi(`${status} codes`, 'No reply', 'this check was not answered', 'na')
      : found.length ? kpi(`${status} codes`, String(found.length), found.map(c => c.code).join(', '), 'bad')
        : kpi(`${status} codes`, 'None', `checked on ${andList(unique(checked, 'ecu'))}`, 'good'));
  }
  const since = rows('readiness').find(i => i.key === 'since_clear');
  const cycle = rows('readiness').find(i => i.key === 'this_cycle');
  if (since) {
    const states = Object.values(since.value.monitors || {});
    const done = states.filter(s => s === 'Complete').length;
    const todo = cycle ? Object.values(cycle.value.monitors || {}).filter(m => m.enabled && !m.complete).length : 0;
    tiles.push(kpi('Readiness monitors', `${done} of ${states.length}`, `complete since cleared${cycle ? ` · ${todo} still to run this drive` : ''}`,
      done === states.length ? 'good' : 'warn'));
  } else tiles.push(kpi('Readiness monitors', 'No reply', 'not read in this snapshot', 'na'));
  const problems = result?.problem_exchanges || [];
  tiles.push(kpi('Replies not usable', problems.length ? String(problems.length) : 'None',
    problems.length ? 'incomplete or unreadable, see below' : 'every reply decoded', problems.length ? 'warn' : 'good'));
  const kpiBox = node('div', 'kpi-row');
  kpiBox.append(...tiles);
  elements.push(kpiBox);

  if (!raw.length) {
    elements.push(append(node('section', 'card'), node('p', 'empty muted', 'No decoded trouble-code response yet. That is not the same as a clean scan.')));
  } else if (!present.length) {
    const checked = unique(empty, 'status').sort((a, b) => (order[a] ?? 9) - (order[b] ?? 9));
    const modules = unique(empty, 'ecu');
    const line = append(node('p', 'codes-clear'),
      node('span', 'sev sev-normal', 'Normal'),
      document.createTextNode(`No trouble codes: ${andList(checked.map(s => s.toLowerCase()))} all checked on ${andList(modules)}, all empty.`));
    elements.push(append(node('section', 'card'), line, rawDetails('Show raw replies', groupEmpty(empty))));
  } else {
    const sorted = present.sort((a, b) => (order[a.status] ?? 9) - (order[b.status] ?? 9) || a.code.localeCompare(b.code));
    const counts = ['Confirmed', 'Pending', 'Permanent']
      .filter(k => present.some(c => c.status === k))
      .map(k => `${present.filter(c => c.status === k).length} ${k.toLowerCase()}`).join(' · ');
    elements.push(node('p', 'fine codes-count', `${counts}. Each code shows its plain meaning, the most likely causes and what to check first.`));
    for (const row of sorted) elements.push(codeCard(row, openFrame, ecuCell));
    const leftover = empty.filter(row => !present.some(c => c.status === row.status));
    if (leftover.length) {
      const statuses = unique(leftover, 'status').sort((a, b) => (order[a] ?? 9) - (order[b] ?? 9));
      elements.push(append(node('section', 'card'), node('p', 'fine', `Other checks empty: ${andList(statuses.map(s => s.toLowerCase()))} on ${andList(unique(leftover, 'ecu'))}.`),
        rawDetails('Show raw replies for the empty checks', groupEmpty(leftover))));
    }
  }
  const notes = result?.attention || [];
  if (notes.length) elements.push(attentionCard(notes, present.length ? 'Also worth a look' : 'Nothing stored, but worth a look'));

  elements.push(fold('Freeze frame · record 0', 'Conditions stored when a code set. A past event, not current readings.',
    table(['Parameter', 'Recorded value', 'Module', 'Raw'], rows('freeze').map(item => {
      const channel = model.catalog[item.key];
      return [channel?.title || 'Trigger code',
        item.value === null ? 'ECU reports no trigger' : `${display(item.value, channel?.unit)} ${channel?.unit || ''}`,
        ecuCell(item.ecu), openFrame(item)];
    }), 'No freeze-frame data was decoded.')));

  // Readiness: since clear and this drive cycle side by side, per monitor.
  const sinceItems = rows('readiness').filter(item => item.key === 'since_clear');
  const cycleItems = rows('readiness').filter(item => item.key === 'this_cycle');
  const readinessRows = [];
  for (const item of sinceItems) {
    readinessRows.push([node('strong', '', 'Check-engine light / code count'),
      `${item.value.mil ? 'Commanded ON' : 'Commanded OFF'} · ${item.value.dtc_count} confirmed emission code(s)`, '', ecuCell(item.ecu), openFrame(item)]);
    const cycleItem = cycleItems.find(c => c.ecu === item.ecu);
    for (const [name, state] of Object.entries(item.value.monitors)) {
      const now = cycleItem?.value.monitors[name];
      const cycleText = !cycleItem ? 'Not read' : !now ? '—' : !now.enabled ? 'Not enabled this cycle'
        : now.complete ? 'Complete' : 'Not complete this cycle';
      readinessRows.push([describe(monitorLabel(name), MONITOR_NOTES[name]),
        node('span', state === 'Complete' ? 'tag ok' : 'tag warn', state === 'Complete' ? 'Complete' : 'Not complete'),
        cycleText, ecuCell(item.ecu), openFrame(cycleItem && now ? cycleItem : item)]);
    }
  }
  const readinessHelp = append(node('div', 'fine'),
    append(node('p'), node('strong', '', 'Since clear: '), READINESS_HELP.since_clear.replace(/^Since codes were last cleared /, '')),
    append(node('p'), node('strong', '', 'This drive cycle: '), READINESS_HELP.this_cycle.replace(/^This drive cycle only /, '')),
    node('p', '', 'The light status shows commanded ON/OFF only; it cannot tell you if it is flashing.'));
  const readinessBody = append(node('div'), readinessHelp, table(['Monitor', 'Since codes cleared', 'This drive cycle', 'Module', 'Raw'],
    readinessRows, 'No monitor status response.'));
  elements.push(fold('Readiness monitors', 'How far emissions monitors have run since codes were cleared, and on this drive cycle.', readinessBody, true));

  // Mode 06 misfire: one row per cylinder with 10-cycle average and current count side by side.
  // Older captures (0.1.7) did not label MID A1; treat A1–AD with TID 0B/0C as misfire counts either way.
  const mode06 = rows('mode06').map(item => {
    const mid = parseInt(item.value.mid, 16);
    if (item.value.cylinder === undefined && mid >= 0xA1 && mid <= 0xAD && ['0B', '0C'].includes(item.value.tid)) {
      return { ...item, value: { ...item.value, cylinder: mid === 0xA1 ? 'all' : mid - 0xA1,
        value: item.value.value ?? item.value.value_raw, max: item.value.max ?? item.value.max_raw, min: item.value.min ?? item.value.min_raw } };
    }
    return item;
  });
  const misfire = new Map();
  for (const item of mode06.filter(i => i.value.cylinder !== undefined)) {
    const key = `${item.ecu}/${item.value.mid}`;
    const entry = misfire.get(key) || { ecu: item.ecu, mid: item.value.mid, cylinder: item.value.cylinder };
    entry[item.value.tid === '0B' ? 'avg' : 'current'] = item;
    misfire.set(key, entry);
  }
  const limitText = it => !it ? '—' : it.value.limit_placeholder || it.value.max === 65535
    ? 'No limit reported (placeholder)' : `${it.value.min}–${it.value.max}`;
  const misfireRows = [...misfire.values()].sort((a, b) => (a.cylinder === 'all' ? -1 : b.cylinder === 'all' ? 1 : a.cylinder - b.cylinder))
    .map(entry => [
      describe(entry.cylinder === 'all' ? 'All cylinders' : `Cylinder ${entry.cylinder}`, `MID ${entry.mid}`),
      entry.avg ? String(entry.avg.value.value) : '—',
      entry.current ? String(entry.current.value.value) : '—',
      limitText(entry.current || entry.avg),
      ecuCell(entry.ecu),
      append(node('span'), ...[...new Map([entry.avg, entry.current].filter(Boolean).map(i => [i.exchange, i])).values()].map(openFrame)),
    ]);
  if (misfireRows.length) elements.push(fold('Misfire counts · Mode 06',
    `${misfireRows.length} result${misfireRows.length === 1 ? '' : 's'} · MID A1 is all cylinders; A2, A3… are cylinders 1, 2…`,
    append(node('div'), node('p', 'fine', 'The 10-cycle value is a weighted average over recent drive cycles; "current" is this or the last completed cycle. A limit of 65535 (0xFFFF) means the ECU reported no real threshold.'),
      table(['Cylinder', '10-cycle avg', 'Current count', 'ECU limit', 'Module', 'Raw'], misfireRows, ''))));
  const monitors = mode06.filter(i => i.value.cylinder === undefined).map(item => [
    describe(midName(item.value.mid), `MID ${item.value.mid} · TID ${item.value.tid}`),
    describe(item.value.unit ? `${item.value.value} ${item.value.unit}` :
      `0x${item.value.value_raw.toString(16).padStart(4,'0')}`, item.value.status || 'scaling not decoded'),
    item.value.unit ? (item.value.max === 65535 ? 'No limit reported (placeholder)' : `${item.value.min} … ${item.value.max}`) :
      `${item.value.min_raw} … ${item.value.max_raw} raw`,
    ecuCell(item.ecu), openFrame(item),
  ]);
  elements.push(fold('Other onboard monitor results · Mode 06', `${monitors.length} result${monitors.length === 1 ? '' : 's'} · the last time each monitor ran, with the ECU's limits`,
    table(['Monitor', 'Value', 'Limits', 'Module', 'Raw'], monitors, 'No other monitor returned a decodable result.')));
  elements.push(fold('Module identity · Mode 09', 'The VIN here is what the car itself reports; the profile is checked against it.',
    table(['Identifier', 'Reported value', 'Module', 'Raw'],
      rows('info').map(item => [item.key, item.value.join(', '), ecuCell(item.ecu), openFrame(item)]), 'No identity response.')));
  if (problems.length) elements.push(fold('Replies that could not be used', `${problems.length} in this snapshot · never treated as normal`,
    table(['Exchange', 'Command', 'Result'], problems.map(p => [button(`#${p.id}`, () => inspect(p.id), 'table-action mono'),
      node('span', 'mono', p.command), STATUS_LABEL[p.status] || p.status]), '')));
  if (result?.next_after) elements.push(node('div', 'notice', 'More records are available in the full export and through MCP.'));
  $('faults-data').replaceChildren(...elements);
}

function renderExerciseState() {
  const status = model.status;
  const live = isLive() && status.phase === 'streaming';
  const physical = ['bluetooth', 'serial'].includes(status.mode);
  const running = status.exercise;
  show('exercise-active', Boolean(running));
  if (running) {
    set('exercise-title', running.title);
    set('exercise-progress', `${Math.floor(running.elapsed)} s of up to ${running.duration} s`);
    set('exercise-prompt', running.prompt || '');
  }
  show('exercise-confirm-field', physical);
  const advertised = selection()?.discovery?.pids || status.advertised || [];
  $('test-kpis').replaceChildren(
    kpi('Guided exercises', String((model.exercises || []).length), 'read-only, you do any physical step'),
    kpi('State', running ? 'Running' : live ? 'Ready' : 'Waiting', running ? running.title : live ? 'connected to the car' : 'needs a live capture', live || running ? 'good' : 'na'),
    kpi('Fuel pressure PIDs', advertised.length ? ['23', '59', '22', '0A'].filter(p => advertised.includes(parseInt(p, 16))).join(' · ') || 'None' : 'Unknown',
      advertised.length ? 'advertised by this car' : 'read after the ECU scan', advertised.length ? '' : 'na'));
  set('exercise-state', running ? 'Running' : !live ? 'Needs a live capture' : status.scan ? 'Waiting for snapshot'
    : 'Ready · vehicle');
  for (const element of by('[data-exercise]')) {
    element.disabled = !live || Boolean(running) || Boolean(status.scan) ||
      (physical && !$('exercise-confirm').checked);
  }
  renderRichTrim();
}

function renderExerciseList() {
  const list = model.exercises || [];
  const rows = list.map(ex => {
    const start = button('Start', () => post('/api/exercise/start', { id: ex.id, confirm: $('exercise-confirm').checked },
      `${ex.title} started. Follow the prompt above.`), 'button small');
    start.dataset.exercise = ex.id;
    return [describe(ex.title, ex.purpose), describe(`About ${Math.round(ex.duration/60*10)/10} min`, ex.instructions),
      node('span', 'mono', ex.needs.join(' ')), start];
  });
  $('exercise-list').replaceChildren(table(['Exercise', 'What you do', 'Mode 01 PIDs', ''], rows, 'No exercises available.'));
  renderExerciseState();
}

function statText(value) {
  if (value && typeof value === 'object' && 'mean' in value) {
    return `mean ${value.mean} (min ${value.min}, max ${value.max}${value.stdev !== undefined ? `, sd ${value.stdev}` : ''}, n=${value.n})`;
  }
  if (value && typeof value === 'object') return Object.entries(value).map(([k, v]) => `${k.replaceAll('_', ' ')}: ${statText(v)}`).join(' · ');
  return value === null || value === undefined ? '—' : String(value);
}

async function renderExerciseResults() {
  const id = model.selected;
  const events = id ? await request(`/api/exercise/results?session=${id}`) : [];
  if (id !== model.selected || model.tab !== 'tests') return;
  const signature = JSON.stringify(events.map(e => e.id));
  if ($('exercise-results').dataset.signature === signature) return;
  $('exercise-results').dataset.signature = signature;
  if (!events.length) { $('exercise-results').replaceChildren(node('p', 'muted empty', 'No exercises recorded in this session yet.')); return; }
  $('exercise-results').replaceChildren(...events.map(event => {
    const body = event.body, result = body.result || {};
    const box = append(node('div', 'reader-entry'),
      append(node('div', 'block-head'), node('h3', '', body.title),
        node('span', body.status === 'finished' ? 'tag ok' : 'tag warn', `${body.status} · ${stamp(event.ts)} · ${body.source || ''}`)));
    if (body.reason) box.append(node('p', 'fine', body.reason));
    if (result.observation) box.append(node('p', '', result.observation));
    if (result.cylinders) {
      box.append(append(node('div', 'table-wrap'), table(['Cylinder', 'Current count (first → last)', 'Rise during watch', '10-cycle avg', 'ECU limit', 'Reads'],
        Object.entries(result.cylinders).map(([cyl, v]) => [cyl === 'all' ? 'All (A1)' : cyl,
          `${v.current_cycle_first ?? '—'} → ${v.current_cycle_last ?? '—'}`, v.rise_during_watch ?? '—',
          v.ten_cycle_average_last ?? '—', v.ecu_limit ?? '—', v.reads]), '')));
    }
    const rest = Object.entries(result).filter(([k]) => !['observation', 'cylinders'].includes(k));
    if (rest.length) {
      const dl = node('dl', 'kv');
      for (const [k, v] of rest) dl.append(node('dt', '', k.replaceAll('_', ' ')), node('dd', '', statText(v)));
      box.append(dl);
    }
    return box;
  }));
}

function renderFuelPressureSources() {
  const session = selection();
  const advertised = session?.discovery?.pids || model.status.advertised || [];
  const has = pid => advertised.includes(pid);
  const known = advertised.length > 0;
  const state = pid => !known ? 'Unknown until the ECU is scanned' : has(pid) ? 'Advertised · polled' : 'Not advertised';
  const enhanced = model.enhanced || {};
  $('fuel-pressure-sources').replaceChildren(table(['Order', 'Source', 'Status on this vehicle', 'Notes'], [
    ['1', describe('Mode 01 PID 23', 'Fuel rail gauge pressure (direct injection) · (256A+B)×10 kPa'), state(0x23),
      'Standard direct-injection rail pressure, used when the ECU advertises it.'],
    ['2', describe('Mode 01 PID 59', 'Fuel rail absolute pressure · (256A+B)×10 kPa'), state(0x59), 'Used when advertised.'],
    ['3', describe('Mode 01 PID 22 / 0A', 'Port-injection style rail pressure'), known ? `${has(0x22) ? '22 advertised' : '22 not advertised'} · ${has(0x0A) ? '0A advertised' : '0A not advertised'}` : 'Unknown',
      'Low-pressure readings; not the DI high-pressure rail.'],
    ['4', describe('Mode 22 enhanced probe', 'Manufacturer-specific identifier'),
      enhanced.enabled ? 'Enabled' : 'Disabled', enhanced.reason || ''],
  ], ''));
}

async function getSessions() {
  model.sessions = await request('/api/sessions');
  const row = s => [s.id, `#${s.id} ${s.name} · ${ORIGIN[s.mode] || s.mode}`];
  const rows = model.sessions.map(row);
  const resumable = model.sessions.filter(s => s.mode !== 'report').map(row);
  opts($('resume-select'), [['', 'New session'], ...resumable]);
  opts($('compare-session-a'), rows, model.selected);
  opts($('compare-session-b'), rows, model.selected);
}

async function compareSegments(side) {
  const id = $('compare-session-'+side).value;
  const info = id ? await request(`/api/session?id=${id}`) : null;
  if ($('compare-session-'+side).value !== id) return;
  opts($('compare-segment-'+side), (info?.segments || []).map(s => [s.id, `#${s.id} ${s.name} · ${stamp(s.started)}`]),
    side === 'b' ? info?.segments.at(-1)?.id : info?.segments[0]?.id);
}

async function renderSessions() {
  await getSessions();
  await Promise.all([compareSegments('a'), compareSegments('b')]);
  const rows = model.sessions.map(s => [
    append(node('div'), button(`${s.id === model.selected ? '● ' : ''}#${s.id} ${s.name}`, async () => {
      selectSession(s.id, false);
      if (s.mode === 'report') await tab('live');
      else await sync(true);
    }), node('span', 'detail', s.source), node('span', 'detail', s.profile)),
    ORIGIN[s.mode] || s.mode, stamp(s.started), s.ended ? duration(s.ended - s.started) : '—',
    node('span', s.ended ? 'tag ok' : 'tag warn', s.ended ? 'Saved' : 'Recording now'),
  ]);
  $('session-list').replaceChildren(table(['Recording', 'Where it came from', 'Started', 'Length', 'Status'], rows, 'No saved captures.'));
  const fromCar = model.sessions.filter(s => ['bluetooth', 'serial'].includes(s.mode));
  const typed = model.sessions.filter(s => s.mode === 'external');
  const latest = fromCar[0];
  const length = s => s?.ended ? duration(s.ended - s.started) : '';
  $('session-kpis').replaceChildren(
    kpi('Recordings', String(model.sessions.length), 'saved on this computer'),
    kpi('Read from the car', String(fromCar.length), 'each one is a connection to your car'),
    kpi('Typed-in notes', String(typed.length), typed.length ? 'measurements you entered from another tool' : 'none yet'),
    kpi('Latest from the car', latest ? stamp(latest.started).replace(/:\d\d$/, '') : 'None', latest ? `#${latest.id}${length(latest) ? ` · ${length(latest)} long` : ' · still recording'}` : 'connect an adapter to record', latest ? '' : 'na'));
  set('timeline-session', model.selected ? `Session #${model.selected}` : '');
  await renderEvents('timeline');
}

function eventDescription(event) {
  const body = event.body;
  if (event.kind === 'external_result') return `${body.name} · ${body.tool}: ${body.result} · Conditions: ${body.conditions} · Source: ${body.reference}`;
  if (event.kind === 'test_result') {
    const measurements = Number.isFinite(body.min_rpm) ? ` · baseline ${body.baseline_rpm} rpm, minimum ${body.min_rpm} rpm` : '';
    return `Legacy rehearsal record (removed feature) · ${body.status}${body.cylinder ? ` · cyl. ${body.cylinder}` : ''}${measurements} · ${body.reason}`;
  }
  if (event.kind === 'exercise_result') return `${body.title} · ${body.status}${body.result?.observation ? ` · ${body.result.observation}` : ''}`;
  if (event.kind === 'exercise_started') return `${body.title || body.id} started`;
  if (event.kind === 'profile_changed') return `Profile changed from “${body.from}” to “${body.to}”`;
  if (event.kind === 'pid_discovery') {
    const responders = Object.keys(body.responders || {});
    return `${body.can_bits}-bit CAN · engine ECU ${body.engine_ecu} · ${body.pids.length} advertised live PIDs` +
      (responders.length ? ` · responding ECUs: ${responders.join(', ')}` : '');
  }
  return Object.entries(body).map(([key, value]) => `${key}: ${value}`).join(' · ');
}

async function renderEvents(target) {
  const id = model.selected;
  const events = id ? await request(`/api/events?session=${id}`) : [];
  if (id !== model.selected) return;
  const rows = events.filter(e => target === 'timeline' || ['test_result', 'external_result', 'exercise_result'].includes(e.kind))
    .map(e => [node('span', 'nowrap', stamp(e.ts)),
      describe(e.kind.replaceAll('_',' '), eventDescription(e)), `#${e.segment}`]);
  $(target).replaceChildren(table(['Local time', 'Event / result', 'Segment'], rows, 'No matching evidence.'));
}

async function runComparison() {
  const key = $('compare-key').value, seconds = Number($('compare-seconds').value);
  if (!Number.isInteger(seconds) || seconds < 5 || seconds > 3600) throw new Error('Enter 5–3600 seconds.');
  const sides = ['a', 'b'].map(side => [
    $('compare-session-'+side).value, $('compare-segment-'+side).value,
  ]);
  if (!sides.every(pair => pair.every(Boolean))) throw new Error('Select two sessions and segments.');
  const series = await Promise.all(sides.map(([session, segment]) =>
    request(`/api/series?session=${session}&segment=${segment}&keys=${key}&start=0&end=${seconds}`)));
  $('comparison').className = '';
  drawChart($('comparison'), series.map((trend,i) => line(key, trend.series[key], i,
    `${i === 0 ? 'A' : 'B'} · ${ORIGIN[model.sessions.find(s => s.id === Number(sides[i][0]))?.mode] || ''} · #${sides[i][0]}/${sides[i][1]} · ${model.catalog[key].title}`, i === 1)),
  0, seconds, 'Neither segment contains this channel at the selected offsets.');
}

const STATUS_LABEL = { ok: 'Decoded', partial: 'Partly decoded', no_data: 'No data', negative: 'Refused',
  unparsed: 'Not decodable', link_error: 'Link error', adapter_ready: 'Adapter OK', adapter_error: 'Adapter error',
  incomplete: 'Incomplete reply' };

async function renderRaw(after = null) {
  const id = model.selected;
  const rows = id ? await request(`/api/raw?session=${id}${after === null ? '' : `&after=${after}`}`) : [];
  if (id !== model.selected || model.tab !== 'raw') return;
  model.rawAfter = after;
  model.rawLast = rows.at(-1)?.id;
  $('next-raw').disabled = after === null || rows.length < 30;
  set('raw-mode', after === null ? 'Latest first' : 'Capture order');
  $('refresh-raw').setAttribute('aria-pressed', String(after === null));
  $('oldest-raw').setAttribute('aria-pressed', String(after !== null));
  const bad = rows.filter(r => ['incomplete', 'link_error', 'adapter_error', 'unparsed', 'negative', 'partial'].includes(r.status)).length;
  const slowest = rows.reduce((m, r) => Math.max(m, r.duration_ms || 0), 0);
  $('raw-kpis').replaceChildren(
    kpi('Shown on this page', String(rows.length), after === null ? 'newest first, 30 per page' : 'in capture order, 30 per page'),
    kpi('Decoded cleanly', String(rows.filter(r => r.status === 'ok').length), 'request and reply understood', 'good'),
    kpi('Problem replies', String(bad), bad ? 'incomplete, refused or unreadable' : 'none on this page', bad ? 'warn' : 'good'),
    kpi('Slowest reply', slowest ? `${slowest.toFixed(0)} ms` : '—', 'adapter round trip'));
  $('raw-list').replaceChildren(table(['#', 'Request', 'What was asked', 'Result', 'ms'], rows.map(frame => {
    const status = node('span', frame.status === 'ok' ? 'tag ok' : ['incomplete', 'link_error', 'adapter_error', 'unparsed'].includes(frame.status) ? 'tag bad' : 'tag warn',
      STATUS_LABEL[frame.status] || frame.status.replaceAll('_', ' '));
    const result = append(node('div'), status);
    if (frame.detail) result.append(node('span', 'detail', frame.detail));
    return [
      append(node('div'), button(`#${frame.id}`, () => inspect(frame.id), 'table-action mono'), node('span', 'detail', stamp(frame.received))),
      node('span', 'mono nowrap', frame.command),
      frame.meaning || '',
      result,
      frame.duration_ms.toFixed(0),
    ];
  }), 'No exchanges on this page.'));
}

async function inspect(id) {
  if (model.tab !== 'raw') await tab('raw');
  const frame = await request(`/api/exchange?id=${id}`);
  set('frame-label', `#${id} · Session #${frame.session} · ${frame.command} · ${stamp(frame.received)}`);
  const explain = frame.explain || {};
  const parts = [];
  const kv = node('dl', 'kv');
  const pair = (k, v) => kv.append(node('dt', '', k), append(node('dd'), v instanceof Node ? v : document.createTextNode(v ?? '')));
  pair('Asked', explain.request || frame.command);
  pair('Result', frame.status === 'incomplete'
    ? 'Incomplete reply: the adapter dropped frames of a multi-frame message. Only fully reassembled responders were decoded; the request was retried once.'
    : explain.status || frame.status);
  if (explain.reply) pair('Adapter reply', explain.reply);
  parts.push(kv);
  for (const responder of explain.responders || []) {
    const box = node('div', 'block');
    box.append(append(node('div', 'block-head'), node('h3', '', `${responder.ecu} · ${responder.role}`)));
    const dl = node('dl', 'kv');
    dl.append(node('dt', '', 'Bytes'), append(node('dd'), node('code', 'mono', responder.payload_hex)));
    if (responder.bytes) dl.append(node('dt', '', 'Byte meaning'), node('dd', '', responder.bytes));
    box.append(dl);
    if (responder.decoded?.length) box.append(append(node('ul'), ...responder.decoded.map(text => node('li', '', text))));
    else box.append(node('p', 'fine', 'Nothing decoded from this responder.'));
    parts.push(box);
  }
  if (explain.issues?.length) parts.push(append(node('div', 'notice warning'), node('strong', '', 'Reassembly issues: '),
    explain.issues.join('; ')));
  $('frame-explain').replaceChildren(...parts);
  set('frame-data', `${frame.detail ? frame.detail+'\n\n' : ''}${frame.raw_text.replace(/\r(?!\n)/g,'\n')}\n\nDecoded:\n${JSON.stringify(frame.items, null, 2)}\n\nExact bytes (base64):\n${frame.raw_base64}`);
  $('frame-panel').scrollIntoView({ block: 'start' });
}

async function renderReference() {
  const topic = $('ref-select').value;
  const result = await request(`/api/reference?topic=${encodeURIComponent(topic)}`);
  if (topic !== $('ref-select').value) return;
  $('reference-body').replaceChildren(markdown(result.markdown));
  $('ref-list').replaceChildren(...[...$('ref-select').options].map(option => {
    const item = button(option.textContent, () => { $('ref-select').value = option.value; renderReference(); }, 'ref-item');
    item.setAttribute('aria-current', String(option.value === topic));
    return item;
  }));
}

function selectSession(id, follow) {
  model.follow = follow;
  if (id !== model.selected) {
    model.selected = id;
    model.info = null;
    model.latest = {};
    model.scanSignature = '';
    model.rawAfter = null;
    model.chartEnd = null;
    set('frame-data', 'Select an exchange to inspect its adapter text and decoded data.');
    $('frame-explain').replaceChildren();
    set('frame-label', '');
  }
}

async function sync(force = false) {
  model.status = await request('/api/state');
  if (model.follow && model.status.session) selectSession(model.status.session, true);
  const id = model.selected;
  if (id) {
    const info = await request(`/api/session?id=${id}`);
    if (id !== model.selected) return;
    model.info = info;
  }
  model.offline = false;
  renderStatus();
  await Promise.all([renderStrip(force), renderCodesBadge(), refreshConnectionFix()]);
  switch (model.tab) {
    case 'live': await renderLive(); break;
    case 'trends': await renderTrends(force); break;
    case 'faults': await renderFaults(force); break;
    case 'sessions': if (force) await renderSessions(); else await renderEvents('timeline'); break;
    case 'raw': if (force) await renderRaw(model.rawAfter); break;
    case 'tests': renderFuelPressureSources(); await renderExerciseResults(); await renderEvents('test-results'); break;
    case 'references': if (force) await renderReference(); break;
  }
}

async function tab(name) {
  model.tab = name;
  for (const item of by('[data-tab]')) {
    if (item.dataset.tab === name) item.setAttribute('aria-current','page');
    else item.removeAttribute('aria-current');
  }
  for (const panel of by('.view')) panel.hidden = panel.id !== `view-${name}`;
  $('main').scrollTo({ top: 0 });
  await sync(true);
}

function connectionFields() {
  const mode = $('connection-mode').value;
  const guided = mode === 'guided';
  const serial = mode === 'serial';
  const manual = mode === 'external';
  show('bluetooth-finder', guided);
  show('address-field', manual || mode === 'bluetooth');
  show('serial-field', serial);
  show('serial-refresh', serial);
  show('baud-field', serial);
  show('channel-field', mode === 'bluetooth');
  show('scope-field', !manual);
  set('address-label', manual ? 'External tool / source' : 'Paired Bluetooth MAC');
  const address = $('connect-form').elements.address;
  address.required = manual || mode === 'bluetooth';
  address.placeholder = manual ? 'Scanner or instrument name' : 'AA:BB:CC:DD:EE:FF';
  $('serial-device').required = serial;
  $('connect-submit').disabled = false;
  set('connect-submit', manual ? 'Start evidence log' : 'Connect and record');
  set('connection-hint', guided ? 'Start parked, with ignition ON and engine off. Select only your own adapter.'
    : mode === 'bluetooth' ? 'Use this only for an already-paired Bluetooth Classic adapter with a known serial channel.'
      : manual ? 'A notes-only session for measurements from other instruments (compression gauge, multimeter). No adapter is opened.'
        : 'Select the USB or serial port your ELM327 created.');
  if (guided) renderBluetooth();
  if (serial) renderSerial();
}

function renderSerial() {
  const ports = $('serial-device');
  $('connect-submit').disabled = !ports.value;
  set('connection-hint', ports.options.length > 1
    ? 'Select a detected ELM327 port, then connect. Keep the car parked, ignition ON and engine off.'
    : 'No serial port detected. Plug in the USB ELM327, then choose Refresh USB ports.');
}

function bluetoothBusy() {
  return ['scanning', 'pairing', 'checking'].includes(model.bluetooth?.phase);
}

function renderBluetooth() {
  const state = model.bluetooth || {};
  const devices = state.devices || [];
  const visible = devices.filter(device => device.preferred || $('show-other-devices').checked);
  const select = $('bluetooth-device');
  const ready = visible.filter(device => device.connectable);
  const busy = bluetoothBusy();
  opts(select, [['', 'Select your adapter'], ...visible.map(device => [
    device.id, `${device.name} · ${device.address.slice(-5)}${device.paired ? ' · paired' : ''}`,
  ])]);
  if (!select.value && ready.length === 1 && !busy) select.value = ready[0].id;
  const chosen = visible.find(device => device.id === select.value);
  show('bluetooth-device-field', visible.length > 0);
  show('show-other-field', devices.some(device => !device.preferred));
  set('bluetooth-device-note', chosen?.description || '');
  const message = state.phase === 'connected' && !model.waitingBluetooth ? 'Select an adapter to reconnect, or search again.'
    : state.message || 'Plug it in and check the power light.';
  set('bluetooth-message', message);
  $('bluetooth-finder').dataset.phase = state.phase || 'idle';
  $('connection-mode').disabled = busy && state.phase !== 'scanning';
  $('find-bluetooth').disabled = busy && state.phase !== 'scanning';
  set('find-bluetooth', state.phase === 'scanning' ? 'Stop search' : devices.length ? 'Search again' : 'Find adapters');
  $('connect-submit').disabled = busy || model.waitingBluetooth || !chosen?.connectable;
  set('connect-submit', ['pairing', 'checking'].includes(state.phase) ? 'Connecting…' : 'Connect and record');
  const prompt = state.prompt;
  show('pairing-prompt', Boolean(prompt));
  show('pairing-code', prompt?.kind === 'pin' || prompt?.kind === 'passkey');
  show('answer-pairing', prompt?.kind !== 'display');
  if (prompt) {
    set('pairing-message', prompt.kind === 'confirm' ? `Confirm code ${prompt.digits} if it matches the adapter.`
      : prompt.kind === 'display' ? `Enter ${prompt.digits} on the adapter.`
        : 'Enter the Bluetooth PIN or passkey from the adapter label or instructions.');
    set('answer-pairing', prompt.kind === 'confirm' ? 'Confirm code' : 'Continue pairing');
  }
}

async function refreshBluetooth(result) {
  const next = result || await request('/api/bluetooth');
  if (!result && model.bluetoothPosting) return;
  model.bluetooth = next;
  if (model.waitingBluetooth && model.bluetooth.session) {
    model.waitingBluetooth = false;
    selectSession(model.bluetooth.session, true);
    $('connect-dialog').close();
    await sync(true);
  } else {
    if (model.bluetooth.phase === 'error' || model.bluetooth.phase === 'idle') model.waitingBluetooth = false;
    if ($('connect-dialog').open && $('connection-mode').value === 'guided') renderBluetooth();
  }
}

async function bluetoothAction(path, fields) {
  model.bluetoothPosting = true;
  try { await refreshBluetooth(await post(`/api/bluetooth/${path}`, fields)); }
  finally { model.bluetoothPosting = false; }
}

async function refreshDevices() {
  const devices = await request('/api/devices');
  const ports = $('serial-device');
  opts(ports, [['', 'Choose a detected port'], ...devices.serial.map(path => [path, path])]);
  if (devices.serial.length === 1) ports.value = devices.serial[0];
  if ($('connection-mode').value === 'serial') renderSerial();
}

function actions() {
  const on = (id, event, fn) => $(id).addEventListener(event, context => act(() => fn(context)));
  const click = (id, fn) => on(id, 'click', fn);
  function form(id, handler) {
    on(id, 'submit', async event => {
      event.preventDefault();
      await handler(Object.fromEntries(new FormData(event.target)), event.target);
    });
  }
  for (const item of by('[data-tab]')) item.addEventListener('click', () => act(() => tab(item.dataset.tab)));
  for (const item of by('[data-close]')) item.addEventListener('click', () => item.closest('dialog').close());
  click('toggle-assistant', () => {
    const closed = !$('assistant').hidden;
    $('assistant').hidden = closed;
    $('workspace').classList.toggle('no-assistant', closed);
    $('toggle-assistant').setAttribute('aria-expanded', String(!closed));
  });
  const openConnection = async mode => {
    if (mode) $('connection-mode').value = mode;
    await Promise.all([getSessions(), refreshDevices()]);
    $('connection-mode').disabled = false;
    connectionFields();
    $('connect-dialog').showModal();
    if ($('connection-mode').value === 'guided') await refreshBluetooth();
  };
  click('open-connect', () => openConnection());
  click('adapter-setup', () => openConnection());
  click('vehicle-pill', () => tab('vehicle'));
  click('trend-export', exportTrendsCsv);
  click('trend-compare', () => tab('sessions').then(() => $('compare-session-a')?.focus()));
  for (const b of by('#trend-range button')) b.addEventListener('click', () => act(async () => {
    trendState.range = b.dataset.range; await renderTrends(true); }));
  for (const b of by('#trim-bank button')) b.addEventListener('click', () => { trendState.bank = b.dataset.bank; drawTrends(); });
  click('overview-usb', () => openConnection('serial'));
  click('overview-connect', async () => {
    await openConnection('guided');
    if (!bluetoothBusy() && !model.bluetooth?.devices.some(device => device.preferred && device.connectable)) {
      await bluetoothAction('scan');
    }
  });
  click('overview-recordings', () => tab('sessions'));
  click('fix-connection', () => startConnectionFix());
  click('fix-connection-run', () => startConnectionFix());
  click('fix-connection-accept', () => startConnectionFix());
  click('fix-connection-dialog', () => { document.getElementById('connect-dialog')?.close(); startConnectionFix(); });
  click('fix-connection-stop', async () => { model.fixer = await post('/api/connection-fix/stop', {}, ''); renderConnectionFix(); });

  click('lookup-vin', async () => {
    model.lookupPending = true;
    renderVehicle(selection());
    try {
      await post('/api/vehicle/lookup', { session: model.selected }, 'Vehicle identification saved.');
      await sync(true);
    } finally {
      model.lookupPending = false;
      renderVehicle(selection());
    }
  });
  click('vehicle-reference', async event => {
    const topic = event.currentTarget.dataset.topic;
    $('ref-select').value = topic;
    await tab('references');
  });
  click('refresh-serial', refreshDevices);
  on('serial-device', 'change', renderSerial);
  on('connection-mode', 'change', async () => {
    if ($('connection-mode').value !== 'guided' && bluetoothBusy()) await post('/api/bluetooth/cancel');
    connectionFields();
    if ($('connection-mode').value === 'guided') await refreshBluetooth();
  });
  on('connect-dialog', 'close', async () => {
    $('pairing-code').value = '';
    if (bluetoothBusy()) await post('/api/bluetooth/cancel');
    model.waitingBluetooth = false;
  });
  click('find-bluetooth', async () => {
    await bluetoothAction(model.bluetooth?.phase === 'scanning' ? 'cancel' : 'scan');
  });
  on('show-other-devices', 'change', renderBluetooth);
  on('bluetooth-device', 'change', renderBluetooth);
  const answerPairing = async () => {
    const value = model.bluetooth?.prompt?.kind === 'confirm' ? true : $('pairing-code').value.trim();
    await bluetoothAction('answer', { value });
    $('pairing-code').value = '';
  };
  click('answer-pairing', answerPairing);
  on('pairing-code', 'keydown', event => {
    if (event.key === 'Enter') { event.preventDefault(); return answerPairing(); }
  });
  const start = async body => {
    const result = await post('/api/capture/start', body);
    selectSession(result.session, true);
    await sync(true);
  };
  form('connect-form', async body => {
    const fields = { ...body, address: body.mode === 'serial' ? body.serial : body.address,
      baud: Number(body.baud), channel: Number(body.channel),
      resume: body.resume ? Number(body.resume) : null };
    if (body.mode === 'guided') {
      model.waitingBluetooth = true;
      renderBluetooth();
      try {
        await bluetoothAction('connect', fields);
      } catch (error) {
        model.waitingBluetooth = false;
        renderBluetooth();
        throw error;
      }
    } else {
      await start(fields);
      $('connect-dialog').close();
    }
  });
  click('stop-capture', async () => { await post('/api/capture/stop', {}, 'Stopping capture.'); await sync(true); });
  // One click = one full diagnostic review of everything recorded in the session. No dialog, no questions.
  let reviewing = false;
  const fullReview = async session => {
    if (!session) throw new Error('Select a session to review.');
    if (reviewing) { toast('A review is already running.'); return; }
    reviewing = true;
    const buttons = ['review-overview', 'review-live', 'review-recording', 'trend-review'];
    for (const id of buttons) { $(id).disabled = true; set(id, 'Reviewing…'); }
    if ($('assistant').hidden) $('toggle-assistant').click();
    window.OpenOBD.assistantView?.('reader');
    const started = Date.now();
    const key = `review-${session}-${started}`;
    const progress = () => reader.add(`Full review · session #${session}`,
      `*Claude is reading every code, monitor, signal and raw exchange in session #${session}… ${Math.round((Date.now()-started)/1000)} s*`, key);
    progress();
    const timer = setInterval(progress, 1000);
    try {
      const { answer } = await post('/api/assistant/ask', { task: 'review', session });
      clearInterval(timer);
      reader.add(`Full review · session #${session}`, answer, key);
      trendState.key = '';
      if (model.tab === 'trends') await renderTrends(true);
    } catch (error) {
      clearInterval(timer);
      reader.add(`Full review · session #${session}`, `**Check soon** The review did not finish: ${error.message}`, key);
      throw error;
    } finally {
      reviewing = false;
      for (const id of buttons) { $(id).disabled = false; set(id, 'Full review with Claude'); }
    }
  };
  for (const id of ['review-overview', 'review-live', 'review-recording', 'trend-review']) {
    click(id, () => fullReview(model.selected));
  }
  const complaintProfile = () => $('complaint-profile').value;
  const loadComplaint = async () => {
    const profile = complaintProfile();
    if (!profile) return;
    const result = await request(`/api/symptoms?profile=${encodeURIComponent(profile)}`);
    if (profile !== complaintProfile()) return;
    $('complaint-text').value = result.text || '';
    set('complaint-status', result.updated ? `Saved ${stamp(result.updated)}` : 'Nothing entered yet');
  };
  window.OpenOBD.loadComplaint = loadComplaint;
  on('complaint-profile', 'change', loadComplaint);
  click('complaint-save', async () => {
    await post('/api/symptoms', { profile: complaintProfile(), text: $('complaint-text').value }, 'Complaint saved for this vehicle profile.');
    await loadComplaint();
  });
  click('open-note', () => $('note-dialog').showModal());
  form('note-form', async (body, form) => {
    await post('/api/capture/note', { ...body, session: model.selected }, 'Observation saved.');
    $('note-dialog').close();
    form.reset();
  });
  click('open-segment', () => {
    set('segment-hint', selection()?.mode === 'external' ? 'This marks a new condition in the evidence log.'
      : 'This marks the time in the same capture and requests a new diagnostic snapshot. It does not change vehicle state.');
    $('segment-dialog').showModal();
  });
  form('segment-form', async body => {
    await post('/api/capture/segment', body, 'Ignition segment requested.');
    $('segment-dialog').close();
  });
  click('take-scan', () => post('/api/capture/scan', {}, 'Snapshot queued.'));
  on('scan-select', 'change', () => renderFaults(true));
  on('preset', 'change', () => { if ($('preset').value !== 'pinned') model.pin = null; return renderLive(); });
  on('window', 'change', renderLive);
  on('chart-scrubber', 'input', () => { model.chartEnd = Number($('chart-scrubber').value); return renderLive(); });
  click('chart-follow', () => { model.chartEnd = null; return renderLive(); });
  on('signal-group', 'change', renderSignals);
  on('signal-search', 'input', renderSignals);
  on('signal-catalog', 'change', renderSignals);
  click('follow-live', async () => { selectSession(model.status.session, true); await sync(true); });
  on('compare-session-a', 'change', () => compareSegments('a'));
  on('compare-session-b', 'change', () => compareSegments('b'));
  click('compare-button', runComparison);
  click('refresh-raw', () => renderRaw());
  click('oldest-raw', () => renderRaw(0));
  click('next-raw', () => renderRaw(model.rawLast));
  form('frame-form', () => inspect(Number($('frame-number').value)));
  form('external-form', async (body, form) => {
    await post('/api/test/record', { ...body, session: model.selected }, 'Operator-entered evidence saved.');
    form.reset();
    await renderEvents('test-results');
  });
  on('ref-select', 'change', renderReference);
  click('reload-page', () => location.reload());
  click('apply-profile', async () => {
    const info = await post('/api/session/profile', { session: model.selected, profile: $('profile-switch').value },
      'Session profile updated. The change is logged in the timeline.');
    model.info = info;
    $('profile-warning-text').dataset.signature = '';
    await sync(true);
  });
  click('exercise-stop', () => post('/api/exercise/stop', {}, 'Stopping exercise.'));
  on('exercise-confirm', 'change', renderExerciseState);
  on('vehicle-select', 'change', () => localStorage.setItem('openobd-profile', $('vehicle-select').value));
  // Text size: scales type and density (paddings, tiles, sidebar, header) via --scale. Remembered per machine.
  const applySize = value => {
    document.documentElement.style.setProperty('--scale', value);
    $('text-size').value = value;
  };
  // 0.1.10: Extra small 75%, Small 85%, Normal 100% (default), Large 115%, Extra large 135%.
  // One-time migrate from 0.1.9 choices (flag openobd-text-scale-v=2) so a later Large ('1.15') is not treated as old Normal.
  const SIZES = ['0.75', '0.85', '1', '1.15', '1.35'];
  const MIGRATE = { '1': '1', '1.15': '1', '1.3': '1', '1.5': '1' };
  const resolveSize = () => {
    try {
      const saved = localStorage.getItem('openobd-text-scale');
      if (localStorage.getItem('openobd-text-scale-v') === '2') return SIZES.includes(saved) ? saved : '1';
      const value = Object.prototype.hasOwnProperty.call(MIGRATE, saved) ? MIGRATE[saved] : (SIZES.includes(saved) ? saved : '1');
      localStorage.setItem('openobd-text-scale', value);
      localStorage.setItem('openobd-text-scale-v', '2');
      return value;
    } catch { return '1'; }
  };
  applySize(resolveSize());
  on('text-size', 'change', () => {
    try { localStorage.setItem('openobd-text-scale', $('text-size').value); localStorage.setItem('openobd-text-scale-v', '2'); } catch {}
    applySize($('text-size').value);
  });
  const applyTheme = theme => {
    const next = theme === 'light' ? 'light' : 'dark';
    document.documentElement.dataset.theme = next;
    const scheme = document.querySelector('meta[name="color-scheme"]');
    if (scheme) scheme.setAttribute('content', next);
    const btn = $('theme-toggle');
    if (btn) {
      const to = next === 'light' ? 'dark' : 'light';
      set('theme-label', to === 'light' ? 'Light theme' : 'Dark theme');
      btn.title = `Switch to ${to} theme`;
      btn.setAttribute('aria-label', btn.title);
      btn.setAttribute('aria-pressed', String(next === 'light'));
    }
  };
  let theme;
  try { theme = localStorage.getItem('openobd-theme'); } catch { theme = null; }
  if (theme !== 'light' && theme !== 'dark') {
    theme = window.matchMedia && window.matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark';
  }
  applyTheme(theme);
  on('theme-toggle', 'click', () => {
    const next = document.documentElement.dataset.theme === 'light' ? 'dark' : 'light';
    try { localStorage.setItem('openobd-theme', next); } catch {}
    applyTheme(next);
  });
  // Assistant views.
  const assistantView = view => {
    $('assistant-reader-tab').setAttribute('aria-selected', String(view === 'reader'));
    $('assistant-terminal-tab').setAttribute('aria-selected', String(view === 'terminal'));
    show('reader', view === 'reader');
    show('terminal-frame', view === 'terminal');
  };
  window.OpenOBD.assistantView = assistantView;
  click('assistant-reader-tab', () => assistantView('reader'));
  click('assistant-terminal-tab', () => assistantView('terminal'));
  click('reader-copy', async () => {
    const text = reader.latest();
    if (!text) throw new Error('Nothing to copy yet.');
    await navigator.clipboard.writeText(text);
    toast('Copied the latest answer.');
  });
  installScrolling();
}

// Keyboard and pen scrolling. Chromium --app windows sometimes leave focus on a button or nowhere,
// so arrow/Page keys did nothing. Route them to the scroll area under the pointer (or the page).
function scrollTarget(from) {
  let element = from instanceof Element ? from : null;
  while (element && element !== document.body) {
    const style = getComputedStyle(element);
    if (/(auto|scroll)/.test(style.overflowY) && element.scrollHeight > element.clientHeight + 2) {
      // At large text sizes the sidebar can overflow; keep arrow keys on the evidence pane
      // (the sidebar scrollbar still works for reaching every nav item).
      if (element.closest('.sidebar, .topbar, .state-message') && !element.closest('#main, .reader-body, .xterm, dialog')) {
        element = element.parentElement;
        continue;
      }
      return element;
    }
    element = element.parentElement;
  }
  const main = document.getElementById('main');
  return main && main.scrollHeight > main.clientHeight + 2 ? main : document.scrollingElement;
}

function installScrolling() {
  let pointerTarget = null;
  // Touchpad two-finger scroll, TrackPoint middle-button scroll and wheels all arrive as wheel events. Over
  // the header or sidebar (which do not scroll themselves) forward them to the content pane. The listener is
  // passive and never calls preventDefault, so it cannot block native scrolling anywhere.
  const forward = event => {
    if (event.ctrlKey || event.defaultPrevented) return;
    const main = document.getElementById('main');
    if (!main || main.contains(event.target)) return;
    // Always forward wheel events from the header/sidebar to the evidence pane, even when
    // those chrome regions can scroll themselves at Extra large text on a short window.
    if (!event.target.closest?.('.sidebar, .topbar, .state-message')) {
      for (let el = event.target; el && el !== document.body; el = el.parentElement) {
        if (/(auto|scroll)/.test(getComputedStyle(el).overflowY) && el.scrollHeight > el.clientHeight + 2) return;
      }
    }
    const unit = event.deltaMode === 1 ? 40 : event.deltaMode === 2 ? main.clientHeight : 1;
    main.scrollBy({ top: event.deltaY * unit, left: event.deltaX * unit, behavior: 'auto' });
  };
  for (const part of ['.topbar', '.state-message', '.sidebar']) {
    document.querySelector(part)?.addEventListener('wheel', forward, { passive: true });
  }
  document.addEventListener('pointermove', event => { pointerTarget = event.target; }, { passive: true });
  document.addEventListener('keydown', event => {
    if (event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey) return;
    const active = document.activeElement;
    if (active?.closest('input, select, textarea, [contenteditable], .xterm, dialog[open]')) return;
    if (document.querySelector('dialog[open]')) return;
    const line = 48;
    const target = scrollTarget(active && active !== document.body ? active : pointerTarget);
    const page = Math.max(120, (target === document.scrollingElement ? window.innerHeight : target.clientHeight) * 0.85);
    const moves = { ArrowDown: line, ArrowUp: -line, PageDown: page, PageUp: -page,
      ' ': event.shiftKey ? -page : page, Home: -Infinity, End: Infinity };
    if (!(event.key in moves)) return;
    if (event.key === ' ' && active?.matches('button, a, summary')) return;
    event.preventDefault();
    const delta = moves[event.key];
    if (Math.abs(delta) === Infinity) target.scrollTo({ top: delta > 0 ? target.scrollHeight : 0 });
    else target.scrollBy({ top: delta, behavior: 'auto' });
  });
  // Pen/stylus: some Wacom/AES pens report as 'pen' and select text instead of scrolling.
  // Drag with the pen on non-interactive areas to scroll; taps still click.
  let drag = null, swallowClick = false;
  document.addEventListener('pointerdown', event => {
    if (event.pointerType !== 'pen' || event.button > 0) return;
    // Buttons, links and summaries still click on a tap; dragging from them scrolls and swallows that click.
    if (event.target.closest('input, select, textarea, .xterm, [role=slider], dialog')) return;
    drag = { id: event.pointerId, y: event.clientY, x: event.clientX, target: scrollTarget(event.target), moved: false };
  });
  document.addEventListener('click', event => {
    if (!swallowClick) return;
    swallowClick = false;
    event.preventDefault();
    event.stopPropagation();
  }, true);
  document.addEventListener('pointermove', event => {
    if (!drag || event.pointerId !== drag.id) return;
    const dy = drag.y - event.clientY, dx = drag.x - event.clientX;
    if (!drag.moved && Math.hypot(dx, dy) < 6) return;
    drag.moved = true;
    document.body.classList.add('pen-dragging');
    drag.target.scrollBy({ top: dy, left: 0 });
    drag.y = event.clientY;
    drag.x = event.clientX;
    event.preventDefault();
  }, { passive: false });
  const end = () => {
    swallowClick = Boolean(drag?.moved);
    if (swallowClick) setTimeout(() => { swallowClick = false; }, 400);
    drag = null;
    document.body.classList.remove('pen-dragging');
  };
  document.addEventListener('pointerup', end);
  document.addEventListener('pointercancel', end);
}

async function tick() {
  try {
    await sync();
    if ($('connect-dialog').open && $('connection-mode').value === 'guided' && !model.bluetoothPosting) await refreshBluetooth();
  }
  catch (error) {
    if (!model.offline) toast(error.message, true);
    model.offline = true;
    renderStatus();
    if (model.tab === 'live' && model.catalog.stft) renderTrims();
  }
  setTimeout(tick, 1250);
}

act(async () => {
  const catalog = await request('/api/catalog');
  model.catalog = Object.fromEntries(catalog.signals.map(signal => [signal.key, signal]));
  model.profiles = catalog.profiles;
  model.exercises = catalog.exercises || [];
  model.richtrim = catalog.richtrim || null;
  model.enhanced = catalog.enhanced_fuel_pressure;
  set('app-version', catalog.version ? `v${catalog.version}` : '');
  opts($('vehicle-select'), catalog.profiles.map(profile => [profile.id, profile.label]), localStorage.getItem('openobd-profile') || 'auto');
  opts($('complaint-profile'), catalog.profiles.map(p => [p.id, p.label]),
    catalog.profiles.some(p => p.id === localStorage.getItem('openobd-profile')) ? localStorage.getItem('openobd-profile') : 'auto');
  opts($('note-label'), catalog.labels.map(label => [label,label]));
  opts($('ref-select'), Object.entries(catalog.references), Object.keys(catalog.references)[0]);
  opts($('compare-key'), catalog.signals.filter(s => s.unit).map(s => [s.key,s.title]), 'rpm');
  actions();
  renderExerciseList();
  renderRichTrim();
  await act(window.OpenOBD.loadComplaint);
  await tick();
});

// ===== v2: status strip, codes badge, Fuel trends (real samples only) =====
const SHORT_ROLE = ecu => {
  const role = ecuRole(ecu);
  if (/Engine/.test(role)) return 'ECM';
  if (/Transmission/.test(role)) return 'TCM';
  if (/ABS|brake/i.test(role)) return 'ABS';
  return ecu;
};
const stripCache = { session: null, at: 0, data: null };

async function renderStrip(force = false) {
  const session = selection();
  const id = session?.id ?? null;
  const live = isLive();
  if (id !== null && (force || stripCache.session !== id || (live && Date.now()-stripCache.at > 5000))) {
    stripCache.session = id;
    stripCache.at = Date.now();
    try { stripCache.data = await request(`/api/link?session=${id}`); } catch { stripCache.data = null; }
  }
  const link = id !== null && stripCache.session === id ? stripCache.data : null;
  const discovery = session?.discovery;
  const value = (id, text, cls = '') => {
    const element = $(id);
    element.textContent = text ?? '—';
    element.className = `v ${text == null ? 'na' : cls}`;
  };
  value('strip-adapter', link?.adapter || null);
  value('strip-protocol', discovery ? `ISO 15765-4 CAN ${discovery.can_bits}/500` : null);
  value('strip-rate', link?.rate ? `${link.rate.toFixed(1)} Hz` : null);
  value('strip-latency', link?.latency ? `${Math.round(link.latency)} ms` : null);
  const volts = link?.volts;
  value('strip-volts', Number.isFinite(volts) ? `${volts.toFixed(1)} V` : null,
    !Number.isFinite(volts) ? '' : volts < 11.8 ? 'bad' : volts < 12.4 ? 'warn' : 'good');
  const ecus = Object.keys(discovery?.responders || {}).sort();
  value('strip-ecus', ecus.length ? ecus.map(SHORT_ROLE).join(' · ') : null);
  const scope = live ? 'live' : session ? `recording #${session.id}` : '';
  for (const key of ['strip-rate', 'strip-latency', 'strip-volts']) $(key).title = scope ? `From ${scope}` : '';
}

async function renderCodesBadge() {
  const id = model.selected;
  const badge = $('codes-badge');
  if (!id) { badge.hidden = true; return; }
  if (model.badgeFor === `${id}/${selection()?.scans?.length}`) return;
  model.badgeFor = `${id}/${selection()?.scans?.length}`;
  try {
    const latest = await request(`/api/scan?session=${id}`);
    const codes = new Set((latest?.codes || []).filter(row => row.code).map(row => `${row.code}/${row.status}`));
    badge.hidden = !latest;
    badge.textContent = String(codes.size);
    badge.classList.toggle('zero', codes.size === 0);
    badge.title = codes.size ? `${codes.size} trouble code${codes.size === 1 ? '' : 's'} in the latest snapshot` : 'No trouble codes in the latest snapshot';
  } catch { badge.hidden = true; }
}

const TREND_CHANNELS = [
  { id: 'stft', label: 'STFT B1', color: '#4CC9F0', w: 1.2, dash: '', unit: '%' },
  { id: 'ltft', label: 'LTFT B1', color: '#4CC9F0', w: 3, dash: '', unit: '%' },
  { id: 'stft_b2', label: 'STFT B2', color: '#FFB547', w: 1.2, dash: '6 4', unit: '%' },
  { id: 'ltft_b2', label: 'LTFT B2', color: '#FFB547', w: 3, dash: '6 4', unit: '%' },
  { id: 'total_b1', label: 'Total B1', color: 'var(--text)', w: 1.8, dash: '', unit: '%', derived: true },
  { id: 'total_b2', label: 'Total B2', color: 'var(--text)', w: 1.8, dash: '6 4', unit: '%', derived: true },
  { id: 'o2_narrow', label: 'O2 B1S1', color: '#A78BFA', w: 1, dash: '', unit: 'V', o2: true },
  { id: 'o2_downstream', label: 'O2 B1S2', color: '#A78BFA', w: 1, dash: '6 4', unit: 'V', o2: true },
  { id: 'lambda_v', label: 'Wideband B1S1', color: '#A78BFA', w: 1, dash: '', unit: 'V', o2: true },
  { id: 'rpm', label: 'RPM context', color: '#8A93A3', w: 6, dash: '', unit: 'rpm', context: true },
];
const trendState = { range: 'drive', bank: 'b1', on: { stft: true, ltft: true, stft_b2: true, ltft_b2: true }, data: null, key: '', review: null };

function signed(value, digits = 1) {
  if (!Number.isFinite(value)) return '—';
  const text = Math.abs(value).toFixed(digits);
  return value > 0.05 ? `+${text}` : value < -0.05 ? `−${text}` : text;
}
function duration(seconds) {
  const s = Math.max(0, Math.round(seconds));
  return s < 60 ? `${s} s` : s < 3600 ? `${Math.floor(s/60)} min ${s%60} s` : `${Math.floor(s/3600)} h ${Math.floor(s%3600/60)} min`;
}
function clock(seconds) {
  const s = Math.max(0, Math.round(seconds));
  return `${String(Math.floor(s/60)).padStart(2,'0')}:${String(s%60).padStart(2,'0')}`;
}
function severity(total) {
  const magnitude = Math.abs(total);
  return magnitude < 5 ? 'good' : magnitude < 10 ? 'warn' : 'bad';
}

async function renderTrends(force = false) {
  const id = model.selected;
  const live = isLive();
  if (trendState.range === 'live' && !live) trendState.range = 'drive';
  const span = trendState.range === 'live' ? 'drive' : trendState.range;
  const key = `${id}/${span}`;
  if (!id) { trendState.data = null; drawTrends(); return; }
  const fresh = force || key !== trendState.key;
  if (!fresh && !(live && Date.now() - (trendState.at || 0) > 4000)) return;   // keep hover state between polls
  {
    trendState.at = Date.now();
    const [data, review] = await Promise.all([
      request(`/api/trends?session=${id}&range=${span}`),
      request(`/api/review/latest?session=${id}`).catch(() => null),
    ]);
    if (id !== model.selected) return;
    trendState.data = data; trendState.key = key; trendState.review = review;
  }
  drawTrends();
}

function drawTrends() {
  const data = trendState.data;
  const session = selection();
  const live = isLive();
  for (const b of by('#trend-range button')) {
    const r = b.dataset.range;
    b.setAttribute('aria-pressed', String(r === trendState.range));
    b.disabled = r === 'live' ? !live : r === 'drive' ? !session : !(data?.available?.[r] > 1);
    b.title = r === 'live' ? (live ? 'Follow the running capture' : 'Available while a capture is running')
      : r === 'drive' ? 'This recording' : data?.available?.[r] > 1
        ? `${data.available[r]} recordings from this VIN in the window` : 'Needs more than one recording from the same ECU-reported VIN in this window';
  }
  const has = id => Boolean(data?.channels?.[id]?.length);
  const trims = has('stft') || has('ltft');
  // Caption
  if (!session) set('trends-caption', 'Select a recording with fuel-trim samples.');
  else if (!trims) set('trends-caption', `#${session.id} · ${stamp(session.started)} · no fuel-trim samples in this recording`);
  else {
    const scope = data.single ? `Drive of ${stamp(data.start)}` : `${data.sessions.length} recordings · ${trendState.range === '7d' ? 'last 7 days' : 'last 30 days'}`;
    const minutes = Math.floor(data.duration/60), seconds = Math.round(data.duration%60);
    const loop = Number.isFinite(data.closed_loop) ? ` · closed loop ${Math.round(data.closed_loop*100)}%` : '';
    set('trends-caption', `${scope} · ${minutes} min ${seconds} s${loop}`);
  }
  $('trend-export').disabled = !trims;
  $('trend-compare').disabled = !session;
  $('trend-review').disabled = !session;
  renderTrendKpis(data, trims);
  renderTrendChart(data, trims);
  renderTrimMap(data, trims);
  renderTrendStats(data, trims);
  renderInsight();
}

function kpi(label, value, sub, cls = '') {
  const tile = node('div', 'kpi');
  tile.append(node('span', 'k', label), node('span', `v ${cls}`, value), node('span', 's', sub));
  return tile;
}

function renderTrendKpis(data, trims) {
  const box = $('trend-kpis');
  if (!trims) { box.replaceChildren(); box.hidden = true; return; }
  box.hidden = false;
  const k = data.kpis || {};
  const tiles = [];
  for (const [bank, label] of [['b1', 'Total trim B1'], ['b2', 'Total trim B2']]) {
    const item = k[`total_${bank}`];
    if (!item) { tiles.push(kpi(label, 'Not available', bank === 'b2' ? 'no Bank 2 trims reported (single-bank engine?)' : 'no trims reported', 'na')); continue; }
    const cls = severity(item.value);
    const idle = Number.isFinite(item.idle) ? ` · ${signed(item.idle)}% at idle` : '';
    const words = cls === 'good' ? 'within ±5% typical band' : item.value > 0 ? 'lean correction' : 'rich correction';
    tiles.push(kpi(label, `${signed(item.value)}%`, `${words}${idle}`, cls));
  }
  if (k.bank_split) tiles.push(kpi('Bank split', `${signed(k.bank_split.value)} pts`, `B2 minus B1 · paired over ${k.bank_split.n} moments`, Math.abs(k.bank_split.value) >= 5 ? 'warn' : ''));
  else tiles.push(kpi('Bank split', 'Not available', 'needs trims from both banks', 'na'));
  const eco = k.economy;
  if (eco?.value) tiles.push(kpi('Est. fuel economy', `${eco.value.toFixed(1)} mpg`, `estimated from MAF · ${eco.gallons.toFixed(2)} gal over ${eco.miles.toFixed(1)} mi`));
  else tiles.push(kpi('Est. fuel economy', 'Not available', eco?.reason || 'needs MAF and vehicle speed', 'na'));
  box.replaceChildren(...tiles);
}

function chipLine(channel) {
  const icon = svg('svg', { viewBox: '0 0 22 8', 'aria-hidden': 'true' });
  icon.append(svg('path', { d: 'M1 4H21', stroke: channel.color, 'stroke-width': Math.min(channel.w, 4),
    'stroke-dasharray': channel.dash, 'stroke-linecap': 'round' }));
  return icon;
}

function renderTrendChart(data, trims) {
  const target = $('fuel-chart');
  const chips = $('trend-chips');
  if (!trims) {
    chips.replaceChildren();
    target.replaceChildren(node('div', 'empty-state', model.selected
      ? 'This recording has no fuel-trim samples (PIDs 06–09). Nothing is drawn rather than guessing.'
      : 'Select a recording in Recordings, or start a capture, to see fuel trims.'));
    set('trend-note', '');
    return;
  }
  const available = TREND_CHANNELS.filter(c => data.channels[c.id]?.length);
  chips.replaceChildren(...available.map(channel => {
    const points = data.channels[channel.id];
    const last = points.at(-1)?.[1];
    const chip = node('button', 'chip');
    chip.type = 'button';
    chip.setAttribute('aria-pressed', String(Boolean(trendState.on[channel.id])));
    const now = node('span', 'now', channel.unit === '%' ? `${signed(last)}%` : channel.unit === 'V' ? `${last.toFixed(2)} V` : `${Math.round(last)}`);
    chip.append(chipLine(channel), document.createTextNode(channel.label + (channel.derived ? ' (derived)' : '')), now);
    chip.title = channel.derived ? 'STFT + LTFT, derived from samples taken together' : `Last sample of ${channel.label}`;
    chip.addEventListener('click', () => { trendState.on[channel.id] = !trendState.on[channel.id]; drawTrends(); });
    return chip;
  }));
  if (!data.single) {
    target.replaceChildren(node('div', 'empty-state',
      `The one-graph view is for a single drive. ${data.sessions.length} recordings are aggregated in the map and stats below.`));
    set('trend-note', '');
    return;
  }
  const W = 1000, H = 300, span = Math.max(1, data.duration);
  const y = v => 150 - v*6;               // ±25% full scale, ±10% dashed guides
  const x = t => t/span*W;
  const plot = svg('svg', { viewBox: `0 0 ${W} ${H}`, 'aria-hidden': 'true' });
  plot.append(svg('rect', { x: 0, y: 90, width: W, height: 120, fill: 'var(--accent)', 'fill-opacity': '0.035' }));
  plot.append(svg('path', { d: 'M0 90H1000M0 210H1000', stroke: 'var(--grid)', 'stroke-dasharray': '3 5', 'vector-effect': 'non-scaling-stroke' }));
  plot.append(svg('path', { d: 'M0 150H1000', stroke: 'var(--axis)', 'vector-effect': 'non-scaling-stroke' }));
  const labels = node('div', 'zone-labels');
  data.phases.forEach((phase, index) => {
    const x0 = x(phase.start), x1 = x(phase.end);
    if (index % 2 === 0) plot.append(svg('rect', { x: x0, y: 0, width: Math.max(0, x1-x0), height: H, fill: 'var(--band)' }));
    if ((x1-x0) > 60) {
      const label = node('span', '', phase.phase[0].toUpperCase() + phase.phase.slice(1));
      label.style.left = `${x0/10}%`;
      labels.append(label);
    }
  });
  const rpm = data.channels.rpm || [];
  if (trendState.on.rpm && rpm.length) {
    const top = Math.max(1000, ...rpm.map(p => p[1]));
    let d = `M${x(rpm[0][0]).toFixed(1)} ${H}`;
    for (const p of rpm) d += `L${x(p[0]).toFixed(1)} ${(H - p[1]/top*H*0.9).toFixed(1)}`;
    d += `L${x(rpm.at(-1)[0]).toFixed(1)} ${H}Z`;
    plot.append(svg('path', { d, fill: 'var(--rpm-fill)' }));
  }
  const clamp = v => Math.max(-25, Math.min(25, v));
  const o2Scale = v => (v - 0.55) * 30;     // O2 volts drawn around the zero line, own scale (tooltip shows volts)
  for (const channel of TREND_CHANNELS) {
    if (channel.context || !trendState.on[channel.id]) continue;
    const points = data.channels[channel.id];
    if (!points?.length) continue;
    let d = '', last = null;
    for (const p of points) {
      const v = channel.o2 ? o2Scale(channel.id === 'lambda_v' ? p[1]/5*1.1 : p[1]) : p[1];
      d += `${!last || p[0]-last > Math.max(4, span/60) ? 'M' : 'L'}${x(p[0]).toFixed(1)} ${y(clamp(v)).toFixed(1)}`;
      last = p[0];
    }
    plot.append(svg('path', { d, fill: 'none', stroke: channel.color, 'stroke-width': channel.w,
      'stroke-dasharray': channel.dash, 'stroke-linejoin': 'round', 'vector-effect': 'non-scaling-stroke' }));
  }
  const cursor = svg('path', { d: 'M0 0V300', stroke: 'var(--text)', 'stroke-opacity': '0.5', 'vector-effect': 'non-scaling-stroke', visibility: 'hidden' });
  plot.append(cursor);
  const box = node('div', 'plot');
  const tip = node('div', 'tooltip');
  tip.hidden = true;
  box.append(plot, labels, tip);
  const nearest = (points, t) => {
    if (!points?.length) return null;
    let lo = 0, hi = points.length-1;
    while (hi-lo > 1) { const mid = (lo+hi) >> 1; if (points[mid][0] < t) lo = mid; else hi = mid; }
    return Math.abs(points[lo][0]-t) <= Math.abs(points[hi][0]-t) ? points[lo] : points[hi];
  };
  const inspect = clientX => {
    const bounds = box.getBoundingClientRect();
    const fraction = Math.min(1, Math.max(0, (clientX-bounds.left)/bounds.width));
    const t = fraction*span;
    cursor.setAttribute('d', `M${fraction*W} 0V300`);
    cursor.setAttribute('visibility', 'visible');
    const phase = data.phases.find(p => t >= p.start && t <= p.end)?.phase;
    const r = nearest(rpm, t);
    const rows = [node('span', 'head', `${clock(t)}${r ? ` · ${Math.round(r[1])} rpm` : ''}${phase ? ` · ${phase}` : ''}`)];
    for (const channel of TREND_CHANNELS) {
      if (channel.context || !trendState.on[channel.id]) continue;
      const p = nearest(data.channels[channel.id], t);
      if (!p) continue;
      const row = node('div', 'row');
      const name = node('span', '', channel.label);
      name.style.color = channel.color;
      row.append(name, node('b', '', channel.unit === '%' ? `${signed(p[1])}%` : `${p[1].toFixed(2)} V`));
      row.title = `Exchange #${p[2]}`;
      rows.push(row);
    }
    tip.replaceChildren(...rows);
    tip.hidden = false;
    const left = fraction*bounds.width;
    tip.style.left = left > bounds.width-200 ? `${left-190}px` : `${left+10}px`;
  };
  box.addEventListener('pointermove', event => inspect(event.clientX));
  box.addEventListener('pointerleave', () => { tip.hidden = true; cursor.setAttribute('visibility', 'hidden'); });
  const yaxis = node('div', 'yaxis');
  for (const [v, text] of [[25, '+25%'], [10, '+10'], [0, '0'], [-10, '−10'], [-25, '−25%']]) {
    const s = node('span', '', text);
    s.style.top = `${y(v)/H*100}%`;
    yaxis.append(s);
  }
  const xaxis = node('div', 'xaxis');
  for (let i = 0; i <= 4; i++) xaxis.append(node('span', '', clock(span*i/4)));
  target.replaceChildren(yaxis, box, xaxis);
  const o2 = available.some(c => c.o2 && trendState.on[c.id]);
  set('trend-note', `Phase bands are derived from recorded RPM and vehicle speed, not reported by the ECU.${o2 ? ' O2 traces are drawn on their own voltage scale around the zero line; hover shows volts.' : ''}${!data.channels.o2_narrow?.length && data.channels.lambda_v?.length ? ' This ECU reports a wideband sensor (PID 24/34) instead of narrowband O2.' : ''}`);
}

function renderTrimMap(data, trims) {
  const target = $('trim-map');
  const b2 = Boolean(data?.map?.b2);
  for (const b of by('#trim-bank button')) {
    b.setAttribute('aria-pressed', String(b.dataset.bank === trendState.bank));
    b.disabled = b.dataset.bank === 'b2' && !b2;
    b.title = b.disabled ? 'No Bank 2 trims reported' : '';
  }
  if (trendState.bank === 'b2' && !b2) trendState.bank = 'b1';
  const grid = data?.map?.[trendState.bank];
  if (!trims || !grid) { target.replaceChildren(node('div', 'empty muted', 'No fuel-trim samples to map.')); return; }
  const axes = data.map_axes;
  const heat = node('div', 'heat');
  const rows = node('div', 'rows');
  (axes.load_ranges || axes.load.map(low => [low, null])).forEach(([low, high]) => rows.append(node('span', '', high === null ? `${low}%+` : `${low}–${high}`)));
  const cells = node('div', 'cells');
  let filled = 0;
  grid.forEach((row, ri) => row.forEach((cell, ci) => {
    const element = node('div', 'cell');
    if (!cell) { element.classList.add('none'); element.textContent = '·'; }
    else {
      filled++;
      const t = Math.min(1, Math.abs(cell.avg)/15);
      element.style.background = cell.avg >= 0 ? `rgba(240,138,36,${(.08 + t*.8).toFixed(3)})` : `rgba(47,127,216,${(.08 + t*.8).toFixed(3)})`;
      element.textContent = signed(cell.avg);
      const [lo, hi] = (axes.load_ranges || [])[ri] || [axes.load[ri], null];
      element.title = `Mean total trim ${signed(cell.avg)}% from ${cell.n} samples · load ${hi === null ? `${lo}%+` : `${lo}–${hi}%`} · ${axes.rpm[ci]}–${axes.rpm[ci+1] ?? '∞'} rpm`;
    }
    cells.append(element);
  }));
  const cols = node('div', 'cols');
  axes.rpm.forEach((low, i) => cols.append(node('span', '', i === 0 ? `<${axes.rpm[1]/1000}k` : `${low >= 1000 ? `${low/1000}k` : low}`)));
  heat.append(rows, cells, cols);
  const scale = node('div', 'heat-scale');
  scale.append(node('span', '', 'Rich −15%'), node('i'), node('span', '', 'Lean +15%'));
  const info = data.map_info?.[trendState.bank] || {};
  const hidden = info.hidden ? ` ${info.hidden} sample${info.hidden === 1 ? '' : 's'} sit in cells with fewer than 3 samples and are not shown.` : '';
  const unmapped = info.unmapped ? ` ${info.unmapped} had no RPM or load reading at that moment.` : '';
  const note = node('p', 'fine', `Each cell is the mean of total trim (short + long) for the samples in it; ${filled} of 48 cells have 3 or more.${hidden}${unmapped} Empty cells mean the engine never ran there in this ${data.single ? 'drive' : 'range'}.`);
  target.replaceChildren(heat, scale, note);
}

function renderTrendStats(data, trims) {
  const target = $('trend-stats');
  if (!trims) { target.replaceChildren(); set('stats-hint', ''); return; }
  const rows = [];
  for (const channel of TREND_CHANNELS) {
    const s = data.stats?.[channel.id];
    if (!s || channel.context) continue;
    const format = v => channel.unit === '%' ? signed(v) : Number.isFinite(v) ? v.toFixed(2) : '—';
    const label = node('span', '', channel.label + (channel.derived ? ' *' : ''));
    label.style.color = channel.color;
    rows.push([label, format(s.avg), format(s.idle), format(s.cruise), format(s.max)]);
  }
  const element = table(['Channel', 'Avg', 'Idle', 'Cruise', 'Max'], rows, 'No channel statistics.');
  element.classList?.add('stats-table');
  target.replaceChildren(element);
  set('stats-hint', `% trim · * derived · ${data.stats?.stft?.n ?? 0} samples`);
}

function renderInsight() {
  const target = $('trend-insight');
  const review = trendState.review;
  const spark = () => {
    const icon = svg('svg', { viewBox: '0 0 24 24', 'aria-hidden': 'true' });
    icon.append(svg('path', { d: 'M12 3v4M12 17v4M3 12h4M17 12h4M6 6l2.5 2.5M15.5 15.5L18 18M6 18l2.5-2.5M15.5 8.5L18 6' }));
    return icon;
  };
  if (!model.selected) { target.hidden = true; return; }
  target.hidden = false;
  if (review?.summary) {
    target.className = 'insight';
    const text = node('span');
    text.append(node('b', '', 'Claude: '), document.createTextNode(review.summary),
      node('span', 'when', `From the full review of #${review.session} · ${stamp(review.time)}`));
    const open = button('Open review', () => {
      if ($('assistant').hidden) $('toggle-assistant').click();
      window.OpenOBD.assistantView?.('reader');
      reader.add(`Full review · session #${review.session}`, review.text, `review-${review.session}-saved`);
    }, 'button small');
    target.replaceChildren(spark(), text);
    target.append(open);
  } else {
    target.className = 'insight prompt';
    target.replaceChildren(node('span', '', 'No completed Claude review for this recording yet.'),
      button('Run full review', () => $('trend-review').click(), 'button small primary'));
  }
}

function exportTrendsCsv() {
  const data = trendState.data;
  if (!data?.channels) return;
  const ids = TREND_CHANNELS.map(c => c.id).filter(id => data.channels[id]?.length);
  const lines = ['channel,seconds_from_start,value,exchange_id'];
  for (const id of ids) for (const [t, v, ex] of data.channels[id]) lines.push(`${id},${t.toFixed(2)},${v},${ex}`);
  const blob = new Blob([lines.join('\n') + '\n'], { type: 'text/csv' });
  const a = node('a');
  a.href = URL.createObjectURL(blob);
  a.download = `openobd-session-${model.selected}-fuel-trends.csv`;
  document.body.append(a);
  a.click();
  setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 1000);
}

// ===== v0.1.11: guided rich running / negative fuel trim suite (read-only) =====
const rich = { data: null, fetched: 0, fetching: false, session: null, pickerSig: '', summarySig: '' };
const RICH_CEL = 'A flashing check-engine light means the engine is misfiring hard enough to damage the catalytic converter. ' +
  'Do not drive under load (no hills, no hard acceleration, no towing). Keep any driving short and gentle, and have it checked before further driving.';
const RICH_STATUS_TAG = { finished: ['ok', 'Has results'], incomplete: ['warn', 'Partial'], skipped: ['', 'Skipped'], cancelled: ['warn', 'Stopped'] };
const RICH_VERDICT_TAG = (code) => (/rich|strong|positive|fast|unsteady|pair|one_|dilution_likely/.test(code || '') ? 'warn' : 'ok');

function richSteps() { return model.richtrim?.steps || []; }

async function richFetch(force = false) {
  if (rich.fetching || !model.selected) return;
  if (!force && Date.now() - rich.fetched < 4000 && rich.session === model.selected) return;
  rich.fetching = true;
  const id = model.selected;
  try {
    const data = await request(`/api/richtrim/results?session=${id}`);
    if (id === model.selected) { rich.data = data; rich.session = id; rich.fetched = Date.now(); }
  } catch (error) { /* shown elsewhere; the card keeps its last data */ }
  finally { rich.fetching = false; }
  renderRichPicker();
  renderRichSummary();
}

function richStart(steps) {
  return post('/api/richtrim/start', { steps, confirm: $('rich-confirm')?.checked === true },
    steps ? 'Test started. Follow the prompt in the box that appears.' : 'Full run started. Follow the prompt in the box that appears.')
    .then(() => richFetch(true));
}

function renderRichPicker() {
  const target = $('rich-picker');
  if (!target || !model.richtrim) return;
  const steps = rich.data?.steps || {};
  const sig = JSON.stringify([richSteps().length, steps]);
  if (target.dataset.sig !== sig) {
    target.dataset.sig = sig;
    const rows = richSteps().map(step => {
      const result = steps[step.id];
      const [cls, label] = result ? (RICH_STATUS_TAG[result.status] || ['', result.status]) : ['', 'Not run'];
      const run = button('Run this step', () => richStart([step.id]), 'button small');
      run.dataset.rich = step.id;
      const info = describe(`${step.num}. ${step.title}`, step.blurb);
      info.append(node('span', 'detail rich-safe', `Safety: ${step.safety}`));
      const tag = append(node('div'), node('span', `tag ${cls}`.trim(), label));
      if (result?.verdict_code) tag.append(node('span', 'detail', result.verdict_code.replaceAll('_', ' ')));
      return [info, tag, run];
    });
    const all = button('Run all steps in the recommended order', () => richStart(null), 'button primary');
    all.dataset.rich = 'all';
    const confirm = node('label', 'check-label confirm');
    const box = node('input');
    box.type = 'checkbox'; box.id = 'rich-confirm';
    box.checked = Boolean(rich.confirmed);
    box.addEventListener('change', () => { rich.confirmed = box.checked; renderRichTrim(); });
    confirm.append(box, document.createTextNode(' Vehicle is parked, transmission in Park, parking brake on, area ventilated'));
    const order = richSteps().length && model.richtrim.run_order
      ? model.richtrim.run_order.map(id => richSteps().find(s => s.id === id)?.num).join(' → ') : '';
    target.replaceChildren(confirm, append(node('div', 'rich-actions'), all,
      node('span', 'fine', `Recommended order by step number: ${order}. Steps can also be run one at a time; results are combined.`)),
      table(['Step', 'Result in this recording', ''], rows, 'No steps available.'));
  }
}

function richReading(label, value, unit = '', digits = 1) {
  const text = value === null || value === undefined ? '—' : (typeof value === 'number' ? value.toFixed(digits) : String(value));
  return append(node('div', 'rich-reading'), node('span', 'rich-label', label), node('b', '', unit && text !== '—' ? `${text} ${unit}` : text));
}

function renderRichActive(suite) {
  const box = $('rich-active');
  const step = suite?.step;
  show('rich-active', Boolean(step));
  if (!step) { box.dataset.sig = ''; return; }
  const plan = suite.plan || [];
  const sig = JSON.stringify([step.id, step.state, step.stage?.key, step.button?.label, step.can_skip, step.skip_label, plan.map(p => p.state)]);
  if (box.dataset.sig !== sig) {
    box.dataset.sig = sig;
    const stage = step.stage ? `Part ${step.stage.index} of ${step.stage.of}: ${step.stage.label}${step.stage.optional ? ' (optional)' : ''}` : 'Ready to start';
    const children = [
      append(node('div', 'rich-head'), node('h3', '', `Step ${step.num}: ${step.title}`),
        node('span', 'tag', step.state === 'waiting' ? 'Waiting for the condition' : step.state === 'recording' ? 'Recording' : step.state === 'question' ? 'Your answer needed' : 'Ready')),
      append(node('div', 'rich-plan'), ...plan.map(p => node('span', `rich-chip ${p.state}`, `${p.num} ${RICH_PLAN_LABEL[p.state] || p.state}`))),
      node('div', 'rich-stage', stage),
      node('p', 'rich-prompt'),
    ];
    children[3].id = 'rich-prompt';
    if (step.safety) children.push(node('p', 'fine rich-safe', `Safety: ${step.safety}`));
    if (step.state === 'recording' || step.state === 'waiting') {
      const bar = append(node('div', 'rich-bar'), node('div', 'rich-bar-fill'));
      bar.firstChild.id = 'rich-bar-fill';
      children.push(bar, node('div', 'fine'));
      children[children.length - 1].id = 'rich-count';
    }
    const actions = node('div', 'rich-actions');
    if (step.button) {
      const go = button(step.button.label, () => post('/api/richtrim/action', { action: 'go' }).then(() => richFetch(true)), 'button primary');
      go.id = 'rich-go';
      actions.append(go, node('span', 'fine'));
      actions.lastChild.id = 'rich-go-why';
    }
    if (step.state === 'question' && step.question) {
      const form = node('div', 'rich-question');
      for (const field of step.question.fields) {
        const select = node('select');
        select.id = `rich-q-${field.key}`;
        select.append(new Option('Choose…', ''), ...field.options.map(([value, label]) => new Option(label, value)));
        form.append(append(node('label', '', field.label), select));
      }
      const submit = button('Save these answers', () => {
        const level = $('rich-q-level').value, smell = $('rich-q-smell').value;
        if (!level || !smell) throw new Error('Answer both questions');
        return post('/api/richtrim/action', { action: 'answer', level, smell }, 'Saved with your symptoms.').then(() => richFetch(true));
      }, 'button primary');
      form.append(submit);
      children.push(form);
    }
    if (step.can_skip) actions.append(button(step.skip_label || 'Skip this step', () => post('/api/richtrim/action', { action: 'skip' }).then(() => richFetch(true)), 'button small'));
    children.push(actions, node('div', 'rich-readings'));
    children[children.length - 1].id = 'rich-readings';
    children.push(node('p', 'notice rich-notice'));
    children[children.length - 1].id = 'rich-notice';
    box.replaceChildren(...children);
  }
  set('rich-prompt', step.prompt || '');
  const cd = step.countdown;
  if ($('rich-bar-fill')) {
    const total = cd?.total, remaining = cd?.remaining;
    const pct = total && remaining !== null && remaining !== undefined ? Math.max(0, Math.min(100, (1 - remaining/total) * 100)) : (cd && total ? Math.min(100, cd.elapsed/total*100) : 0);
    $('rich-bar-fill').style.width = `${pct}%`;
    set('rich-count', !cd ? '' : step.state === 'waiting' ? `Waiting ${Math.round(cd.elapsed)} s (gives up after ${Math.round(cd.total)} s)`
      : remaining !== null && remaining !== undefined ? `${remaining.toFixed(0)} s left of ${cd.total} s (recorded ${Math.round(cd.elapsed)} s)`
      : `Recording ${Math.round(cd.elapsed)} s`);
  }
  if ($('rich-go') && step.button) {
    $('rich-go').disabled = !step.button.enabled;
    set('rich-go-why', step.button.why || '');
  }
  const live = suite.live || {};
  $('rich-readings').replaceChildren(
    richReading('Short-term trim', live.stft, '%'), richReading('Long-term trim', live.ltft, '%'), richReading('Total trim', live.total, '%'),
    richReading('Engine speed', live.rpm, 'rpm', 0), richReading('Coolant', live.coolant, '°C', 0), richReading('Lambda', live.lambda, '', 3),
    richReading('MAP', live.map, 'kPa', 0), richReading('Rail pressure', live.rail, 'MPa', 2));
  const notice = step.notice || '';
  $('rich-notice').hidden = !notice;
  set('rich-notice', notice);
}
const RICH_PLAN_LABEL = { done: 'done', skipped: 'skipped', current: 'now', pending: '', incomplete: 'partial', cancelled: 'stopped' };

function niceTicks(lo, hi, count = 4) {
  const step = (hi - lo) / count;
  return Array.from({ length: count + 1 }, (_, i) => lo + step * i);
}

function drawMapChart(opts) {
  // opts: series [[t, kpa]], rpm [[t, rpm]], marks [[t, cyl, rise]], xmin, xmax, baro
  const W = 720, H = 210, L = 46, R = 46, T = 22, B = 24;
  const root = svg('svg', { viewBox: `0 0 ${W} ${H}`, class: 'map-chart', role: 'img',
    'aria-label': 'Manifold pressure over time with engine speed and misfire marks' });
  const series = opts.series || [];
  if (series.length < 2) { root.append(svg('text', { x: W/2, y: H/2, class: 'chart-text', 'text-anchor': 'middle' }, 'Waiting for MAP readings…')); return root; }
  const xs = series.map(p => p[0]);
  const xmin = opts.xmin ?? Math.min(...xs), xmax = opts.xmax ?? Math.max(...xs);
  const vals = series.map(p => p[1]);
  let lo = Math.min(...vals) - 2, hi = Math.max(...vals) + 2;
  if (hi - lo < 14) { const mid = (hi + lo) / 2; lo = mid - 7; hi = mid + 7; }
  const px = x => L + (x - xmin) / Math.max(1e-6, xmax - xmin) * (W - L - R);
  const py = v => T + (1 - (v - lo) / (hi - lo)) * (H - T - B);
  for (const tick of niceTicks(lo, hi)) {
    root.append(svg('line', { x1: L, x2: W - R, y1: py(tick), y2: py(tick), class: 'chart-grid' }),
      svg('text', { x: L - 5, y: py(tick) + 4, class: 'chart-text', 'text-anchor': 'end' }, tick.toFixed(0)));
  }
  root.append(svg('text', { x: 4, y: 12, class: 'chart-text' }, 'MAP kPa'));
  const rpm = opts.rpm || [];
  if (rpm.length > 1) {
    const rmax = Math.max(...rpm.map(p => p[1]), 1) * 1.15;
    const ry = v => T + (1 - v / rmax) * (H - T - B);
    root.append(svg('polyline', { points: rpm.map(p => `${px(p[0]).toFixed(1)},${ry(p[1]).toFixed(1)}`).join(' '), class: 'chart-rpm', fill: 'none' }),
      svg('text', { x: W - R + 5, y: 12, class: 'chart-text' }, 'rpm'),
      svg('text', { x: W - R + 5, y: ry(rmax / 1.15) + 4, class: 'chart-text' }, Math.round(rmax / 1.15).toString()));
  }
  let lastLabel = -1e9;
  for (const mark of opts.marks || []) {
    if (mark[0] < xmin || mark[0] > xmax) continue;
    root.append(svg('line', { x1: px(mark[0]), x2: px(mark[0]), y1: T, y2: H - B, class: 'chart-miss' }));
    if (px(mark[0]) - lastLabel > 46) {
      root.append(svg('text', { x: px(mark[0]) + 3, y: T - 3, class: 'chart-miss-text' }, `cyl ${mark[1]}`));
      lastLabel = px(mark[0]);
    }
  }
  root.append(svg('polyline', { points: series.map(p => `${px(p[0]).toFixed(1)},${py(p[1]).toFixed(1)}`).join(' '), class: 'chart-map', fill: 'none' }));
  for (const p of series.slice(-1)) root.append(svg('circle', { cx: px(p[0]), cy: py(p[1]), r: 3, class: 'chart-dot' }));
  root.append(svg('text', { x: L, y: H - 6, class: 'chart-text' }, opts.xlabel || `${Math.round(xmax - xmin)} s`));
  return root;
}

function renderRichMap(suite) {
  const box = $('rich-map');
  const view = suite?.live?.map_view;
  const stepId = suite?.step?.id;
  const show_ = Boolean(view && (stepId === 'map' || rich.mapSticky));
  rich.mapSticky = stepId === 'map';
  show('rich-map', show_);
  if (!show_) { box.dataset.built = ''; return; }
  if (!box.dataset.built) {
    box.dataset.built = '1';
    box.replaceChildren(
      append(node('div', 'card-head'), node('h3', '', 'MAP live view (fast MAP-only polling)'), node('span', 'tag', ''), ),
      node('div', 'rich-map-kpis'), node('div', 'rich-map-chart'),
      node('p', 'fine rich-honest', 'Honest limits: OBD gives MAP in whole kPa, a few to about 20 readings a second at best. A valve event repeats dozens of times a second at idle, so this cannot resolve individual valve events, and OBD carries no sensor voltage. A fluctuation limit in volts (such as 0.4 V) needs an oscilloscope or a back-probed MAP signal wire. This view shows only gross unsteadiness, and anything it shows is suggestive, not proof of a cam lobe problem.'));
    box.firstChild.lastChild.id = 'rich-map-tag';
    box.children[1].id = 'rich-map-kpis';
    box.children[2].id = 'rich-map-chart';
  }
  const f = (v, d = 1) => (v === null || v === undefined ? '—' : Number(v).toFixed(d));
  set('rich-map-tag', view.probing ? `Testing polling: ${view.mode}` : `${f(view.hz)} readings/s · ${view.mode || 'plain requests'}`);
  const latestRpm = (view.rpm || []).slice(-1)[0]?.[1];
  $('rich-map-kpis').replaceChildren(
    richReading('MAP now', view.map, 'kPa', 0), richReading('Achieved rate', view.hz, 'Hz'),
    richReading('Baro (0133)', view.baro, 'kPa', 0), richReading('MAP − baro', view.vs_baro, 'kPa'),
    richReading('Last 5 s min', view.win_min, 'kPa', 0), richReading('Last 5 s max', view.win_max, 'kPa', 0),
    richReading('Swing (max − min)', view.win_p2p, 'kPa', 0), richReading('Std-dev', view.win_std, 'kPa', 2),
    richReading('Engine speed', latestRpm, 'rpm', 0));
  $('rich-map-chart').replaceChildren(drawMapChart({ series: view.series, rpm: view.rpm, marks: view.marks, xmin: -60, xmax: 0, xlabel: 'last 60 seconds (right edge = now) · red lines = misfire-count rise' }));
}

function renderRichTrim() {
  if (!$('rich-card') || !model.richtrim) return;
  const status = model.status;
  const live = isLive() && status.phase === 'streaming';
  const physical = ['bluetooth', 'serial'].includes(status.mode);
  const suite = status.exercise?.suite || null;
  set('rich-warning', RICH_CEL);
  set('rich-state', suite ? 'Running' : !live ? 'Needs a live capture' : status.scan ? 'Waiting for snapshot' : 'Ready · vehicle');
  show('rich-picker', !suite);
  renderRichPicker();
  renderRichActive(suite);
  renderRichMap(suite);
  const confirmed = !physical || $('rich-confirm')?.checked;
  for (const element of by('[data-rich]')) element.disabled = !live || Boolean(suite) || Boolean(status.scan) || !confirmed;
  if (model.tab === 'tests' && (suite ? false : true)) richFetch(rich.wasRunning === true);
  rich.wasRunning = Boolean(suite);
}

function richFlagBlock(text, cls = 'notice') { return node('div', cls, text); }

function mapResultBlock(step) {
  const wrap = node('div', 'rich-map-result');
  const rows = step.rows || {};
  const names = { idle: 'Idle', hold2500: '2500 rpm', load: 'Under load' };
  const stats = Object.entries(rows).map(([key, row]) => [names[key] || key, row.map.mean, row.map.min, row.map.max, row.map.peak_to_peak,
    row.map.stdev, `${row.map.swing_median ?? '—'} / ${row.map.swing_p90 ?? '—'}`, row.map.hz ?? '—',
    row.baro_kpa !== null && row.baro_kpa !== undefined ? `${row.baro_kpa} (${row.vs_baro_kpa > 0 ? '+' : ''}${row.vs_baro_kpa})` : '—',
    row.rpm ? Math.round(row.rpm.mean) : '—', row.misfire_rises.length]);
  wrap.append(append(node('div', 'table-wrap'), table(['Stage', 'Mean kPa', 'Min', 'Max', 'Swing', 'Std-dev', '2 s swing median / p90', 'Hz', 'Baro (MAP−baro)', 'rpm', 'Misfire rises'], stats, 'No MAP rows.')));
  for (const [key, row] of Object.entries(rows)) {
    const t0 = row.points[0]?.[0] ?? 0;
    const series = row.points.map(p => [p[0] - t0, p[1]]);
    const rpm = (row.rpm_points || []).map(p => [p[0] - t0, p[1]]);
    const marks = (row.misfire_rises || []).map(e => [e.t - t0, e.cylinder, e.rise]);
    wrap.append(node('div', 'rich-chart-title', `${names[key] || key}: MAP over ${Math.round(series.at(-1)?.[0] || 0)} s`),
      drawMapChart({ series, rpm, marks, xlabel: `${Math.round(series.at(-1)?.[0] || 0)} s` }));
  }
  return wrap;
}

function renderRichSummary() {
  const result = rich.data?.result;
  const target = $('rich-summary');
  if (!target) return;
  const sig = result ? `${result.time}|${result.steps ? Object.keys(result.steps).length : 0}` : '';
  if (target.dataset.sig === sig) return;
  target.dataset.sig = sig;
  if (!result) {
    set('rich-result-tag', 'No results yet');
    target.replaceChildren(node('p', 'muted empty', 'Run a step above. Results from every step in this recording are combined here.'));
    return;
  }
  const summary = result.summary || {};
  set('rich-result-tag', `${summary.tested_steps ?? 0} of ${richSteps().length} steps · ${stamp(result.time)}`);
  const parts = [];
  parts.push(richFlagBlock(summary.safety_warning || RICH_CEL, 'rich-warning'));
  parts.push(append(node('div', 'rich-headline'), node('span', `tag ${summary.severity === 'check soon' ? 'warn' : ''}`, (summary.severity || 'note').toUpperCase()),
    node('b', '', ` ${summary.headline || ''}`)));
  for (const flag of summary.flags || []) parts.push(node('div', 'notice rich-flag', flag));
  const im = summary.idle_map;
  if (im) {
    const text = `Idle MAP ${im.mean_kpa} kPa (${im.source})` + (im.swing_p90_kpa !== undefined && im.swing_p90_kpa !== null
      ? `, 2-second swing ${im.swing_p90_kpa} kPa, std-dev ${im.stdev}, ${im.hz} readings/s, ${im.misfire_rises} misfire-count rise(s) while recording.` : '.') +
      ' Gross unsteadiness only: OBD cannot resolve valve events or show sensor voltage.';
    parts.push(node('p', 'fine', text));
  }
  parts.push(node('h3', 'subhead', 'Ranked likely causes'));
  (summary.ranked || []).forEach((item, i) => {
    const d = node('details', 'rich-cause');
    if (i < 2) d.open = true;
    d.append(append(node('summary'), node('b', '', `${i + 1}. ${item.label}`), node('span', `tag ${item.score >= 1 ? 'warn' : ''}`.trim(), `${item.confidence} · ${item.score > 0 ? '+' : ''}${item.score}`)));
    for (const [key, name] of [['for', 'For'], ['against', 'Against'], ['neutral', 'Not conclusive']]) {
      for (const text of item[key]) d.append(append(node('p', `fine rich-ev ${key}`), node('b', '', `${name}: `), document.createTextNode(text)));
    }
    d.append(append(node('p', 'fine rich-ev next'), node('b', '', 'Next: '), document.createTextNode(item.next)));
    parts.push(d);
  });
  parts.push(node('h3', 'subhead', 'Step results'));
  for (const id of Object.keys(result.steps || {}).sort((a, b) => (result.steps[a].num || 99) - (result.steps[b].num || 99))) {
    const step = result.steps[id];
    const d = node('details', 'rich-step');
    d.append(append(node('summary'), node('b', '', `${step.num}. ${step.title}`), node('span', `tag ${RICH_VERDICT_TAG(step.verdict_code)}`, step.verdict_code ? step.verdict_code.replaceAll('_', ' ') : step.status)));
    d.append(node('p', '', step.verdict || step.reason || 'No result.'));
    for (const line of step.cite || []) d.append(node('p', 'fine mono-line', line));
    if (id === 'map' && step.rows) d.append(mapResultBlock(step));
    parts.push(d);
  }
  if ((summary.not_run || []).length) parts.push(node('p', 'fine', `Not run or without results: ${summary.not_run.map(s => `${s.num}. ${s.title}`).join(', ')}.`));
  const links = append(node('p', 'fine'), document.createTextNode('References: '));
  const refLinks = summary.links || [];
  refLinks.forEach((link, i) => {
    if (i) links.append(document.createTextNode(' · '));
    const a = node('a', '', link.title);
    a.href = link.url; a.target = '_blank'; a.rel = 'noreferrer noopener';
    links.append(a);
  });
  if (refLinks.length) parts.push(links);
  parts.push(node('p', 'fine', `${summary.heuristic || ''} ${summary.read_only || ''}`));
  target.replaceChildren(...parts);
}
