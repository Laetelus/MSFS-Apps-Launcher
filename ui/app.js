/* ===== JAVASCRIPT - DATA & UTILITIES ===== */
// Application state variables
let cfg = null,           // Full config object with all profiles
    curGame = "",         // Currently selected game executable name
    sel = -1,             // Currently selected app index in the current profile
    dragFrom = -1,        // Track drag-and-drop source index
    picking = false,      // True while the "choose your game" list is showing
    viewingSettings = false, // True while the settings page is showing
    unsaved = false,      // True when there are unsaved changes
    pathValidity = {};    // Cache of path validity checks {path: true/false}

// Helper functions
const $ = s => document.querySelector(s);  // Shorthand for querySelector
const val = (a, k, d) => a[k] === undefined ? d : a[k];  // Get value with default fallback
const template = name => document.getElementById(`tpl-${name}`).content.cloneNode(true);

// Game / sim helpers
const normSim = v => { v = (v || '').trim(); return !v ? '' : /\.exe$/i.test(v) ? v : v + '.exe'; };  // Add .exe if missing
const say = t => { $('#status').textContent = t; };  // Update status message
const updateUnsaved = () => { $('#ft').classList.toggle('unsaved', unsaved); $('#save').disabled = !unsaved; };
const touch = () => { unsaved = true; say('Unsaved changes'); updateUnsaved(); };  // Mark as modified
const simLabel = s => !s ? '' : /2024/.test(s) ? 'MSFS 2024' : /^FlightSimulator\.exe$/i.test(s) ? 'MSFS 2020' : s.replace(/\.exe$/i, '');  // Display name for a game

// Logging functions
// The log is a rolling window (last 50 lines). Instead of rebuilding the whole list every
// second (which resets the scroll position), we only drop lines that scrolled out of the
// window and append the new ones. Auto-follow only happens while you are at the bottom.
let logKeys = [];          // keys of the lines currently shown
let logPinned = true;      // true while the view is scrolled to the bottom
const logKey = l => (l.date || '') + ' ' + l.time + '|' + l.msg;
const logNode = l => {
  const entry = template('log-entry').firstElementChild;
  entry.querySelector('.log-date').textContent = l.date || '';
  entry.querySelector('.log-time').textContent = l.time || '';
  entry.querySelector('.log-msg').textContent = l.msg || '';
  return entry;
};

const logBox = $('#logscontent');
logBox.style.overflowAnchor = 'none';   // we compensate manually below
logBox.addEventListener('scroll', () => {
  logPinned = logBox.scrollHeight - logBox.scrollTop - logBox.clientHeight <= 10;
});

const renderLogs = async () => {
  const logs = await pywebview.api.get_launcher_logs(50);
  const keys = logs.map(logKey);

  // Find how many old lines dropped off the top: the shown lines (minus `drop`)
  // must match the start of the new list.
  let drop = logKeys.length, overlap = 0;
  for (let k = 0; k <= logKeys.length; k++) {
    const n = logKeys.length - k;
    if (n > keys.length) continue;
    let same = true;
    for (let j = 0; j < n; j++) if (logKeys[k + j] !== keys[j]) { same = false; break; }
    if (same) { drop = k; overlap = n; break; }
  }

  if (drop === 0 && overlap === keys.length) return;   // nothing new, leave the view alone

  // Keep the lines you are reading in place when old lines are removed above them
  const anchor = !logPinned && drop > 0 ? logBox.children[drop] : null;
  const before = anchor ? anchor.getBoundingClientRect().top : 0;
  for (let i = 0; i < drop; i++) logBox.firstElementChild.remove();
  if (anchor) logBox.scrollTop -= before - anchor.getBoundingClientRect().top;

  for (const log of logs.slice(overlap)) logBox.append(logNode(log));
  logKeys = keys;

  if (logPinned) logBox.scrollTop = logBox.scrollHeight;   // only follow if already at the bottom
};

/* ===== SIM STATUS + START BUTTON ===== */
// gui.py owns the state (running / starting) and pushes every change via
// window.onSimState, so the page never polls and never guesses.
let sim = { exe: '', running: false, launchable: false, starting: false };

function renderSim() {
  const pill = $('#simpill'), btn = $('#launchsim');
  const show = !!curGame && !!profile() && !picking;
  pill.hidden = !show;
  btn.hidden = !show || !sim.launchable;   // no detected Store/Steam install: can't start it
  if (!show) return;
  const state = sim.running ? 'on' : sim.starting ? 'starting' : 'off';
  pill.dataset.state = state;
  $('#simtext').textContent = { on: 'Running', starting: 'Starting…', off: 'Not running' }[state];
  btn.disabled = state !== 'off';
  $('#launchsimtext').textContent = state === 'starting' ? 'Starting…' : 'Start MSFS';
}

window.onSimState = s => {
  if (s.exe !== sim.exe) return;   // state of a game we no longer show
  const wasStarting = sim.starting;
  sim.running = s.running;
  sim.starting = s.starting;
  if (s.timedOut) say("MSFS didn't start. Check the Xbox app or Steam, then try again.");
  else if (wasStarting && !s.starting && !s.running) say('MSFS closed before it finished starting.');
  renderSim();
};

// Point the watcher at the selected game and refresh the header
async function syncSimWatch() {
  if (!curGame) { renderSim(); return; }
  Object.assign(sim, await pywebview.api.watch_game(curGame));
  renderSim();
}

document.addEventListener('click', async e => {
  if (!e.target.closest('#launchsim')) return;
  sim.starting = true;   // show it right away; gui.py confirms with the result below
  renderSim();
  const r = await pywebview.api.launch_sim();
  if (!r.ok) {
    sim.starting = false; renderSim(); say(r.error);
    return;
  }
  sim.running = r.running; sim.starting = r.starting;
  renderSim();
  say('Starting MSFS. Your apps start with it as usual.');
});

// Get the current profile
const profile = () => cfg.profiles[curGame] || null;

// Insert an enabled app right after the last enabled one, so it stays above the
// disabled apps at the bottom. Returns the index it was inserted at.
const insertAfterEnabled = (apps, app) => {
  let last = -1;
  apps.forEach((x, i) => { if (val(x, 'enabled', true)) last = i; });
  apps.splice(last + 1, 0, app);
  return last + 1;
};

const showTemplate = (target, name) => {
  target.replaceChildren(template(name));
};

// Check if all app paths exist
async function checkAllPaths() {
  const prof = profile();
  if (!prof || !prof.apps) return;
  
  // Re-check every time: an app can be uninstalled/moved while the GUI is open
  for (const app of prof.apps) {
    if (app.path) {
      pathValidity[app.path] = await pywebview.api.check_path_exists(app.path);
    }
  }
}

// Keep the "path missing" marking current without re-rendering the list
async function refreshPathMarks() {
  const prof = profile();
  if (!prof || !prof.apps) return;
  await checkAllPaths();
  document.querySelectorAll('#list .card').forEach(card => {
    const a = prof.apps[+card.dataset.i];
    if (a) markInvalid(card, a);
  });
  const warn = document.querySelector('#det .pwarn');
  const cur = prof.apps[sel];
  if (warn && cur) warn.hidden = !!pathValidity[cur.path];
}

// Red marking + hover tooltip for an app whose executable no longer exists
function markInvalid(card, a) {
  const bad = !pathValidity[a.path];
  card.classList.toggle('invalid', bad);
  card.title = bad ? `Can't find this executable:\n${a.path || '(no path set)'}\nIt may have been uninstalled or moved.` : '';
}

/* ===== BLANK-WINDOW WATCHDOG (see src/diag.py) ===== */
// Once a second, ask for one animation frame. It draws nothing (no GPU work); it only
// proves the page's frame loop still runs. Browsers pause frames while the page is
// hidden or covered, so Python ignores this value unless the page reports "visible".
let lastFrameAt = Date.now();
setInterval(() => requestAnimationFrame(() => { lastFrameAt = Date.now(); }), 1000);
async function diagPing() {
  try {
    await pywebview.api.diag_ping({
      visible: document.visibilityState === 'visible',
      frameAgeMs: Date.now() - lastFrameAt,
      nodes: document.body ? document.body.getElementsByTagName('*').length : 0,
    });
  } catch (e) { /* Python side busy or closing */ }
}

/* ===== INITIALIZATION ===== */
// When page loads and connects to Python backend
window.addEventListener('pywebviewready', async () => {
  cfg = await pywebview.api.get_config();  // Load full config with all profiles
  cfg.settings = cfg.settings || {};       // GUI settings live inside the config
  // Restore the last selected game, or pick the first one
  const games = Object.keys(cfg.profiles || {});
  curGame = cfg.lastGame && games.includes(cfg.lastGame) ? cfg.lastGame : games[0] || '';
  if (curGame && profile()) {
    sel = profile().apps.length ? 0 : -1;
  } else {
    sel = -1;
  }
  await checkAllPaths();  // Check all paths for validity
  await renderLogs();  // Load initial logs
  
  // Refresh logs every 1 second
  setInterval(renderLogs, 1000);
  setInterval(refreshPathMarks, 3000);   // notice uninstalled / moved apps
  setInterval(diagPing, 2000);           // blank-window watchdog (src/diag.py)
  window.addEventListener('focus', refreshPathMarks);

  render();  // Display everything
  syncSimWatch();  // Sim status + Start button for the selected game
  firstRunSetup();  // Offer to add the launcher to exe.xml the first time
});

// Logs panel toggle
document.addEventListener('click', e => {
  if (e.target.closest('.logs-header')) {
    $('#logspanel').classList.toggle('collapsed');
  }
});

// Settings page: open/close, toggles and dropdowns (saved immediately)
document.addEventListener('click', async e => {
  const b = e.target.closest('[data-act="settings"], [data-act="settingsback"]');
  if (b && cfg) { viewingSettings = b.dataset.act === 'settings'; await render(); return; }
  const t = e.target.closest('.tog[data-setting]');
  if (t && cfg) {
    const key = t.dataset.setting;
    cfg.settings[key] = !cfg.settings[key];
    t.classList.toggle('on', cfg.settings[key]);
    t.setAttribute('aria-pressed', String(cfg.settings[key]));
    pywebview.api.save_settings(cfg.settings);
  }
});
document.addEventListener('change', e => {
  const s = e.target.closest('select[data-setting]');
  if (s && cfg) { cfg.settings[s.dataset.setting] = s.value; pywebview.api.save_settings(cfg.settings); }
});

/* ===== MSFS INTEGRATION (exe.xml) ===== */
// Settings > MSFS integration: one row per MSFS installation found, with a status dot
// (green = connected, red = something is wrong, grey = not added) and the actions that apply.
const XACT = { add: ['Add', 'pri'], fix: ['Fix', 'pri'], remove: ['Remove', 'sec dng'] };
const setNote = (el, note) => {
  el.textContent = note ? note.text : '';
  el.className = 'xnote' + (note ? (note.ok ? ' ok' : ' bad') : '');
};

function fillXRow(row, st, note) {
  row.dataset.id = st.id;
  row.dataset.state = st.state;
  row.querySelector('.xname').textContent = `${st.sim} \u00b7 ${st.store}`;
  row.querySelector('.xmsg').textContent = st.message;
  const path = row.querySelector('.xpath');
  path.textContent = path.title = st.path;
  setNote(row.querySelector('.xnote'), note);
  const open = document.createElement('button');
  open.className = 'sec sm';
  open.dataset.xopen = '';
  open.textContent = 'Open folder';
  const btns = [open];
  for (const a of st.actions) {
    const b = document.createElement('button');
    b.className = XACT[a][1] + ' sm';
    b.dataset.xact = a;
    b.textContent = XACT[a][0];
    btns.push(b);
  }
  row.querySelector('.xbtns').replaceChildren(...btns);
}

async function loadIntegration() {
  const list = $('#xlist');
  if (!list) return;
  const items = await pywebview.api.exe_xml_status();
  if (!list.isConnected) return;   // the page was closed while loading
  if (!items.length) {
    const none = document.createElement('div');
    none.className = 'xempty';
    none.textContent = 'No MSFS installation was found on this PC.';
    list.replaceChildren(none);
    return;
  }
  list.replaceChildren(...items.map(st => {
    const row = template('xrow').firstElementChild;
    fillXRow(row, st);
    return row;
  }));
}

document.addEventListener('click', async e => {
  const b = e.target.closest('#xlist button');
  if (!b) return;
  const row = b.closest('.xrow'), id = row.dataset.id;
  if (b.dataset.xopen !== undefined) { pywebview.api.exe_xml_open_folder(id); return; }
  const buttons = row.querySelectorAll('button');
  buttons.forEach(x => { x.disabled = true; });
  setNote(row.querySelector('.xnote'), { ok: true, text: 'Working...' });
  const r = await pywebview.api[b.dataset.xact === 'remove' ? 'exe_xml_remove' : 'exe_xml_add'](id);
  if (r.status) {
    const text = r.ok ? r.message + (r.backup ? ` Backup saved to ${r.backup}` : '') : r.error;
    fillXRow(row, r.status, { ok: r.ok, text });
  } else {
    buttons.forEach(x => { x.disabled = false; });
    setNote(row.querySelector('.xnote'), { ok: false, text: r.error });
  }
});

// First time the GUI opens: offer to connect to exe.xml. "Not now" is remembered, and the
// same thing stays available in Settings.
async function firstRunSetup() {
  if (!cfg || cfg.settings.setupDone) return;
  const items = await pywebview.api.exe_xml_status();
  const todo = items.filter(i => i.actions.includes('add') || i.actions.includes('fix'));
  if (!todo.length) {
    if (items.length && items.every(i => i.state === 'ok')) finishSetup();   // already connected
    return;
  }
  const modal = $('#modal');
  modal.replaceChildren(template('setup'));
  const list = modal.querySelector('.mlist');
  for (const st of todo) {
    const row = template('mrow').firstElementChild;
    row.dataset.id = st.id;
    row.querySelector('.xdot').classList.add(st.state === 'error' ? 'error' : 'ok');   // green: location found
    row.querySelector('.xname').textContent = `${st.sim} \u00b7 ${st.store}`;
    row.querySelector('.xpath').textContent = st.path;
    row.querySelector('.xpath').title = st.path;
    list.append(row);
  }
  modal.hidden = false;
  modal.querySelector('#msetup-add').focus();
}

function finishSetup() {
  cfg.settings.setupDone = true;
  pywebview.api.save_settings(cfg.settings);
}

function closeSetup(skipped) {
  $('#modal').hidden = true;
  $('#modal').replaceChildren();
  finishSetup();
  if (skipped) say('You can add the launcher to exe.xml later in Settings.');
}

document.addEventListener('click', async e => {
  const modal = $('#modal');
  if (modal.hidden) return;
  if (e.target.closest('#msetup-skip')) { closeSetup(true); return; }
  if (e.target.closest('#msetup-close')) { closeSetup(false); return; }
  const add = e.target.closest('#msetup-add');
  if (!add) return;
  const rows = [...modal.querySelectorAll('.mrow')];
  modal.querySelectorAll('button').forEach(b => { b.disabled = true; });
  let failed = 0;
  for (const row of rows) {
    const r = await pywebview.api.exe_xml_add(row.dataset.id);
    row.querySelector('.xdot').className = 'xdot ' + (r.ok ? 'ok' : 'error');
    setNote(row.querySelector('.xnote'), { ok: r.ok, text: r.ok ? r.message + (r.backup ? ` Backup saved to ${r.backup}` : '') : r.error });
    if (!r.ok) failed++;
  }
  if (!failed) { setTimeout(() => closeSetup(false), 1800); say('Added to exe.xml.'); }
  else {
    const btn = modal.querySelector('#msetup-add');
    btn.id = 'msetup-close';
    btn.textContent = 'Close';
    btn.disabled = false;
    modal.querySelector('#msetup-skip').hidden = true;
    finishSetup();
  }
});
document.addEventListener('keydown', e => {
  if (e.key === 'Escape' && !$('#modal').hidden && $('#msetup-skip') && !$('#msetup-skip').disabled) closeSetup(true);
});

/* ===== RENDERING FUNCTIONS ===== */
// Create chip tags showing app properties (start time, window state, etc.)
function chips(a) {
  const d = val(a, 'delay', 0);
  const startText = a.start === 'session'
    ? `After flight ready${d ? ' +' + d + ' s' : ''}`
    : d ? `After ${d} s` : 'With Sim';
  const start = template('chip').firstElementChild;
  start.classList.add('a');
  start.textContent = startText;
  const result = document.createDocumentFragment();
  result.append(start);
  if (val(a, 'closeOnExit', true)) {
    const close = template('chip').firstElementChild;
    close.textContent = 'Closes on exit';
    result.append(close);
  }
  return result;
}

// Themed dropdown used for every <select>. The real <select> stays in the page (hidden)
// so values and change events keep working; the popup list is our own, not the grey OS one.
function enhanceSelects(root) {
  root.querySelectorAll('select').forEach(select => {
    const dd = document.createElement('div');
    dd.className = 'dd';
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'dd-btn';
    btn.setAttribute('aria-haspopup', 'listbox');
    btn.setAttribute('aria-expanded', 'false');
    btn.setAttribute('aria-label', select.getAttribute('aria-label') || '');
    const label = document.createElement('span');
    btn.append(label);
    btn.insertAdjacentHTML('beforeend', '<svg class="dd-chev" width="12" height="12" viewBox="0 0 12 12" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2.5 4.5 6 8l3.5-3.5"/></svg>');
    const menu = document.createElement('div');
    menu.className = 'dd-menu';
    menu.setAttribute('role', 'listbox');
    const sync = () => {
      label.textContent = select.options[select.selectedIndex]?.textContent || '';
      menu.querySelectorAll('.dd-opt').forEach(o => o.classList.toggle('on', o.dataset.v === select.value));
    };
    for (const opt of select.options) {
      const o = document.createElement('div');
      o.className = 'dd-opt';
      o.setAttribute('role', 'option');
      o.dataset.v = opt.value;
      o.textContent = opt.textContent;
      menu.append(o);
    }
    select.classList.add('dd-native');
    select.before(dd);
    dd.append(btn, menu, select);
    sync();
  });
}
const closeDropdowns = except => document.querySelectorAll('.dd.open').forEach(d => {
  if (d !== except) { d.classList.remove('open'); d.querySelector('.dd-btn').setAttribute('aria-expanded', 'false'); }
});
document.addEventListener('click', e => {
  const opt = e.target.closest('.dd-opt');
  if (opt) {
    const dd = opt.closest('.dd'), select = dd.querySelector('select');
    select.value = opt.dataset.v;
    dd.querySelector('.dd-btn span').textContent = opt.textContent;
    dd.querySelectorAll('.dd-opt').forEach(o => o.classList.toggle('on', o === opt));
    select.dispatchEvent(new Event('change', { bubbles: true }));
    closeDropdowns();
    return;
  }
  const btn = e.target.closest('.dd-btn');
  if (btn) {
    const dd = btn.closest('.dd'), open = !dd.classList.contains('open');
    closeDropdowns(dd);
    dd.classList.toggle('open', open);
    btn.setAttribute('aria-expanded', String(open));
    return;
  }
  closeDropdowns();
});
document.addEventListener('keydown', e => { if (e.key === 'Escape') closeDropdowns(); });

// Fill the settings page with the saved values
function renderSettings() {
  const page = template('settings');
  page.querySelectorAll('[data-setting]').forEach(el => {
    const v = cfg.settings[el.dataset.setting];
    if (el.classList.contains('tog')) {
      el.classList.toggle('on', !!v);
      el.setAttribute('aria-pressed', String(!!v));
    } else if (v !== undefined) el.value = v;
  });
  enhanceSelects(page);
  $('#settingspage').replaceChildren(page);
  loadIntegration();
}

// Main render function - update both list and detail panel,
// or show the standalone settings page instead of both
async function render() { 
  await checkAllPaths();
  $('#main').hidden = $('#det').hidden = viewingSettings;
  $('#settingspage').hidden = !viewingSettings;
  document.querySelector('.side-btn').classList.toggle('active', viewingSettings);
  if (viewingSettings) { renderSettings(); return; }
  renderList();
  renderDetail();
}

// "Choose your game" list. Known games need no file picker (Windows blocks selecting
// the exe inside Xbox / Game Pass install folders), so their process names are built in.
const GAMES = [['MSFS 2024', 'FlightSimulator2024.exe', '24'], ['MSFS 2020', 'FlightSimulator.exe', '20']];

// Render the app list (left/center area)
function renderList() {
  const prof = profile();
  const has = !!curGame && prof;
  const n = prof ? prof.apps.length : 0;
  const label = simLabel(curGame);
  
  // Without a game, hide everything that depends on one and show the empty state
  for (const id of ['#game', '#watch', '#add', '#count']) $(id).hidden = !has;
  $('#addgame').textContent = curGame ? 'Change game' : '+ Add game';
  $('#title').textContent = has ? label : 'No game yet';
  $('#sim').textContent = curGame || 'game.exe';  // Display current game executable
  renderSim();

  if (picking) {
    const picker = template('game-picker');
    const options = picker.querySelector('.game-options');
    for (const [name, exe, tile] of GAMES) {
      const option = template('game-option').firstElementChild;
      option.dataset.game = exe;
      option.querySelector('.tile').textContent = tile;
      option.querySelector('.nm b').textContent = name;
      option.querySelector('.nm span').textContent = exe;
      options.append(option);
    }
    $('#list').replaceChildren(picker);
    return;
  }
  
  if (!has) {
    showTemplate($('#list'), 'no-game');
    return;
  }
  
  $('#gname').textContent = label;
  $('#gcount').textContent = n;
  $('#count').textContent = n + ' app' + (n === 1 ? '' : 's') + ' \u00b7 launch order';
  if (!n) {
    showTemplate($('#list'), 'no-apps');
    return;
  }

  const cards = document.createDocumentFragment();
  prof.apps.forEach((a, i) => {
    const card = template('app-card').firstElementChild;
    const enabled = val(a, 'enabled', true);
    card.dataset.i = i;
    card.draggable = enabled;
    card.classList.toggle('sel', i === sel);
    card.classList.toggle('off', !enabled);
    markInvalid(card, a);
    card.querySelector('.tile').textContent = (a.name || '?')[0].toUpperCase();
    card.querySelector('.nm b').textContent = a.name || '';
    const path = card.querySelector('.nm span');
    path.textContent = a.path || '';
    path.title = a.path || '';
    card.querySelector('.chips').append(chips(a));
    const enabledToggle = card.querySelector('.tog');
    enabledToggle.classList.toggle('on', enabled);
    enabledToggle.dataset.en = i;
    enabledToggle.setAttribute('aria-pressed', String(enabled));
    cards.append(card);
  });
  $('#list').replaceChildren(cards);
}

// Window dropdown: saved value -> help text
const WINDOW_HINTS = {
  minimized: 'Opens minimized to the taskbar.',
  normal: 'Opens in a normal window.',
  tray: '',   // the warning box explains this one
};

// Render the detail panel on the right (shows/edits selected app)
function renderDetail() {
  const prof = profile();
  if (!curGame || !prof) { showTemplate($('#det'), 'detail-empty'); return; }
  const a = prof.apps[sel];
  if (!a) { showTemplate($('#det'), 'select-empty'); return; }
  const session = a.start === 'session', d = val(a, 'delay', 0), wnd = val(a, 'window', 'minimized');
  const detail = template('app-detail');
  const name = a.name || '';
  const nameTile = detail.querySelector('.dh .tile');
  nameTile.textContent = (name || '?')[0].toUpperCase();
  const nameInput = detail.querySelector('#f-name');
  nameInput.value = name;
  const path = detail.querySelector('.path');
  path.textContent = a.path || '';
  path.title = a.path || '';
  detail.querySelector('.pwarn').hidden = !!pathValidity[a.path];

  detail.querySelector('[data-v="sim"]').classList.toggle('on', !session);
  detail.querySelector('[data-v="session"]').classList.toggle('on', session);
  detail.querySelector('[data-field="start-hint"]').textContent = session
    ? 'Starts once a flight has loaded and you are in the aircraft.'
    : 'Starts as soon as the sim is running.';
  detail.querySelector('#f-delay').value = d;
  detail.querySelector('[data-field="delay-hint"]').textContent = session
    ? 'Counted from when the flight is ready.'
    : 'Counted from when the sim starts, not from the previous app.';
  const closeToggle = detail.querySelector('[data-flag="closeOnExit"]');
  const closeOnExit = val(a, 'closeOnExit', true);
  closeToggle.classList.toggle('on', closeOnExit);
  closeToggle.setAttribute('aria-pressed', String(closeOnExit));
  const windowMode = wnd === 'maximized' ? 'normal' : wnd in WINDOW_HINTS ? wnd : 'minimized';
  detail.querySelector('#f-window').value = windowMode;
  const windowHint = detail.querySelector('[data-field="window-hint"]');
  windowHint.textContent = WINDOW_HINTS[windowMode];
  windowHint.hidden = windowMode === 'tray';
  detail.querySelector('.twarn').hidden = windowMode !== 'tray';
  enhanceSelects(detail);
  detail.querySelector('#f-args').value = (a.args || []).join(' ');
  $('#det').replaceChildren(detail);
}

/* ===== EVENT HANDLERS ===== */
// Handle clicks on buttons and cards
document.addEventListener('click', async e => {
  const t = e.target.closest('button, .card'); if (!t || !cfg) return;
  const prof = profile();
  const a = prof ? prof.apps[sel] : null;
  
  // Toggle app enabled/disabled - check this BEFORE checking for card clicks
  if (t.classList.contains('tog') && t.dataset.en !== undefined) {
    e.stopPropagation();
    const apps = prof;
    const x = prof.apps[+t.dataset.en];
    if (!x) return;
    const selected = prof.apps[sel];            // remember which app is selected
    x.enabled = !val(x, 'enabled', true);

    // Keep enabled apps on top, disabled apps at the bottom.
    prof.apps.splice(+t.dataset.en, 1);         // take the app out of the list
    if (x.enabled) {
      insertAfterEnabled(prof.apps, x);         // Re-enabled: right after the last enabled app
    } else {
      prof.apps.push(x);                        // Disabled: goes to the very bottom
    }
    sel = prof.apps.indexOf(selected);          // selection follows the app, not the row

    touch();
    await render();
    return;
  }
  
  // Add or change the game
  if (t.dataset.act === 'addgame') { picking = true; viewingSettings = false; await render(); return; }
  if (t.dataset.act === 'gamecancel') { picking = false; await render(); return; }
  if (t.dataset.game || t.dataset.act === 'gamebrowse') {
    let exe = t.dataset.game;
    if (!exe) { const p = await pywebview.api.browse_exe(); if (!p) return; exe = p.split(/[\\/]/).pop(); }
    exe = normSim(exe);
    
    // Create a new profile for this game if it doesn't exist
    if (!cfg.profiles) cfg.profiles = {};
    if (!cfg.profiles[exe]) {
      cfg.profiles[exe] = { apps: [] };
    }
    
    curGame = exe;
    cfg.lastGame = exe;
    syncSimWatch();   // watch (and offer to start) the newly selected game
    sel = cfg.profiles[exe].apps.length ? 0 : -1;
    picking = false;
    touch();
    await render();
    return;
  }
  
  if (!prof) return;  // Need a profile for the rest
  
  // Toggle behavior flags
  if (t.dataset.flag) {
    a[t.dataset.flag] = !val(a, t.dataset.flag, true);
    touch(); await render(); return;
  }
  // Segmented control buttons (start type)
  if (t.dataset.set) {
    if (t.dataset.set === 'start') { if (t.dataset.v === 'session') a.start = 'session'; else delete a.start; }
    touch(); await render(); return;
  }
  // Click on app card to select it
  if (t.dataset.i !== undefined) { sel = +t.dataset.i; viewingSettings = false; await render(); return; }
  // Add new app button
  if (t.id === 'add') {
    const p = await pywebview.api.browse_exe(); if (!p) return;
    if (prof.apps.some(app => app.path === p)) { 
      say('This app is already in the list'); 
      return; 
    }
    const appName = p.split(/[\\/]/).pop().replace(/\.exe$/i, '');
    // New apps are enabled, so they go after the last enabled app (above the disabled ones)
    sel = insertAfterEnabled(prof.apps, { name: appName, path: p, delay: 0, closeOnExit: true });
    touch(); 
    await render(); 
    return;
  }
  // Open the app's folder (nearest existing one if it was uninstalled)
  if (t.id === 'open-folder') {
    const r = await pywebview.api.open_app_folder(a.path);
    if (!r.ok) say(r.error);
    return;
  }
  // Remove button - delete app
  if (t.id === 'remove') {
    prof.apps.splice(sel, 1); 
    sel = Math.min(sel, prof.apps.length - 1); 
    touch(); 
    await render(); 
    return; 
  }
  // Save button - write config to file
  if (t.id === 'save') {
    if (!curGame) { say('Add a game first.'); return; }
    const r = await pywebview.api.save_config(cfg);
    if (r.ok) { 
      unsaved = false; 
      updateUnsaved(); 
      say('Saved! Changes apply the next time the sim starts.'); 
    } else {
      say('Not saved: ' + r.error);
    }
  }
});

// Window dropdown in the detail panel
document.addEventListener('change', async e => {
  if (e.target.id !== 'f-window' || !cfg) return;
  const a = profile()?.apps[sel];
  if (!a) return;
  a.window = e.target.value;
  touch(); await render();
});

// Handle text input changes
document.addEventListener('input', async e => {
  if (!cfg) return;
  const prof = profile();
  if (!prof) return;
  
  const id = e.target.id, a = prof.apps[sel], v = e.target.value;
  
  if (!a) return;
  
  // App name
  if (id === 'f-name') a.name = v;
  // Launch arguments
  else if (id === 'f-args') { const parts = v.trim().split(/\s+/).filter(Boolean); if (parts.length) a.args = parts; else delete a.args; }
  // Delay value
  else if (id === 'f-delay' || id === 'f-range') {
    a.delay = Math.max(0, parseInt(v, 10) || 0);
    if (id === 'f-range') $('#f-delay').value = a.delay; else $('#f-range').value = Math.min(a.delay, 300);
  } else return;
  
  touch(); await renderList();   // list only, so the field keeps focus
});

// Handle spinner buttons
document.addEventListener('click', async e => {
  if (e.target.closest('[data-spin]')) {
    e.preventDefault(); e.stopPropagation();
    const btn = e.target.closest('[data-spin]'), inp = $('#f-delay'), prof = profile(), a = prof ? prof.apps[sel] : null;
    if (!inp || !a) return;
    const delta = btn.dataset.spin === 'up' ? 1 : -1;
    inp.value = Math.max(0, parseInt(inp.value, 10) + delta);
    a.delay = Math.max(0, parseInt(inp.value, 10));
    touch(); await renderList();
  }
}, true);

/* ===== DRAG AND DROP HANDLERS ===== */
// Start dragging an app card
document.addEventListener('dragstart', e => {
  const c = e.target.closest('.card'); if (!c) return;
  if (c.classList.contains('off')) { e.preventDefault(); return; }   // disabled apps are locked
  dragFrom = +c.dataset.i; e.dataTransfer.effectAllowed = 'move'; e.dataTransfer.setData('text/plain', String(dragFrom));
  c.classList.add('drag');
});

// Drag over a card
document.addEventListener('dragover', e => {
  const c = e.target.closest('.card'); if (!c || dragFrom < 0) return;
  document.querySelectorAll('.card.over').forEach(x => x.classList.remove('over'));
  if (c.classList.contains('off')) return;   // can't drop onto the disabled section
  e.preventDefault();
  c.classList.add('over');
});

// Drop to reorder
document.addEventListener('drop', async e => {
  const c = e.target.closest('.card'); if (!c || dragFrom < 0) return;
  if (c.classList.contains('off')) return;   // can't drop onto the disabled section
  e.preventDefault();
  const to = +c.dataset.i;
  const prof = profile();
  if (to !== dragFrom && prof) {
    const cur = prof.apps[sel], [m] = prof.apps.splice(dragFrom, 1);
    prof.apps.splice(to, 0, m); sel = prof.apps.indexOf(cur); touch();
  }
});

// End drag
document.addEventListener('dragend', async () => { dragFrom = -1; if (cfg) await render(); });