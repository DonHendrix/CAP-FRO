/* FRO flight board: shows what the background flight monitor (GitHub Actions,
   monitor/monitor.py) last saw for the squadron's aircraft, with map, return times
   and on-screen alerts. The ADS-B feeds don't allow browsers to read them directly,
   so the monitor fetches them and saves state.json on the monitor-state branch. */
{
const DEFAULT_TAILS = ['N389CP', 'N780CP'];
const POLL_MS = 60000;
const STORE = 'fro-board-v1';
// Private-ish ntfy.sh topic the background email monitor reads return times from.
// Must match ctl_topic in monitor/config.json.
const CTL = 'https://ntfy.sh/cap-fro-ctl-37ade2439a';

// Where the monitor saves its latest status. The API answers fresh; raw is a cached fallback.
const STATUS_API = 'https://api.github.com/repos/DonHendrix/CAP-FRO/contents/state.json?ref=monitor-state';
const STATUS_RAW = 'https://raw.githubusercontent.com/DonHendrix/CAP-FRO/monitor-state/state.json';
const LOST_MIN = 10;            // must match lost_minutes in monitor/config.json
const STALE_MS = 12 * 60000;   // monitor normally checks every 5 min (every 1 min in flight)

const $ = id => document.getElementById(id);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

// ---------- saved state ----------
function load() {
  try { return JSON.parse(localStorage.getItem(STORE)) || {}; } catch { return {}; }
}
const saved = load();
const S = {
  tails: Array.isArray(saved.tails) && saved.tails.length ? saved.tails : DEFAULT_TAILS.slice(),
  opts: Object.assign({ takeoff: true, landing: true, lost: true, overdue: true, squawk: true, sound: true, wake: false }, saved.opts),
  returns: saved.returns || {},   // tail -> epoch ms expected back
  last: saved.last || {},         // tail -> {status, lat, lon, alt, at, type}
};
function persist() {
  try { localStorage.setItem(STORE, JSON.stringify(S)); } catch {}
}

// Runtime state per tail (not saved)
const R = {};          // tail -> {ac, status, trail:[], overdueAlerted, squawkAlerted}
let lastPoll = 0;
let polling = false;

// ---------- helpers ----------
const fmtTime = ms => new Date(ms).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
function ago(ms) {
  const s = Math.max(0, Math.round((Date.now() - ms) / 1000));
  if (s < 60) return `${s} sec ago`;
  const m = Math.round(s / 60);
  if (m < 60) return `${m} min ago`;
  const h = Math.floor(m / 60);
  if (h < 48) return `${h} hr ${m % 60} min ago`;
  return new Date(ms).toLocaleDateString();
}
const sleep = ms => new Promise(r => setTimeout(r, ms));

// Tell the background monitor about a return time or a "down safe" confirmation.
function tellMonitor(msg) {
  fetch(CTL, { method: 'POST', body: JSON.stringify(msg) }).catch(() => {});
}
// Pick up return times set on another device in the last 12 hours.
async function syncReturns() {
  try {
    const res = await fetch(CTL + '/json?poll=1&since=12h', { cache: 'no-store' });
    if (!res.ok) return;
    const latest = {};
    for (const ln of (await res.text()).split('\n')) {
      try {
        const ev = JSON.parse(ln);
        if (ev.event !== 'message') continue;
        const m = JSON.parse(ev.message);
        if (m.t === 'ret' && S.tails.includes(m.tail)) latest[m.tail] = m.at;
      } catch {}
    }
    let changed = false;
    for (const [tail, at] of Object.entries(latest)) {
      if ((S.returns[tail] || null) !== (at || null)) {
        if (at) S.returns[tail] = at; else delete S.returns[tail];
        changed = true;
      }
    }
    if (changed) { persist(); buildCards(); render(); }
  } catch {}
}

async function fetchStatus() {
  try {
    const r = await fetch(STATUS_API, { headers: { Accept: 'application/vnd.github.raw+json' }, cache: 'no-cache' });
    if (r.ok) return await r.json();
  } catch {}
  try {
    const r = await fetch(STATUS_RAW + '?m=' + Math.floor(Date.now() / 60000), { cache: 'no-store' });
    if (r.ok) return await r.json();
  } catch {}
  return null;
}

// ---------- alerts ----------
let audioCtx = null;
function beep(urgent) {
  if (!S.opts.sound) return;
  try {
    audioCtx = audioCtx || new (window.AudioContext || window.webkitAudioContext)();
    const n = urgent ? 3 : 1;
    for (let i = 0; i < n; i++) {
      const o = audioCtx.createOscillator(), g = audioCtx.createGain();
      o.frequency.value = urgent ? 880 : 660;
      o.connect(g); g.connect(audioCtx.destination);
      const t0 = audioCtx.currentTime + i * 0.35;
      g.gain.setValueAtTime(0.0001, t0);
      g.gain.exponentialRampToValueAtTime(0.4, t0 + 0.02);
      g.gain.exponentialRampToValueAtTime(0.0001, t0 + 0.28);
      o.start(t0); o.stop(t0 + 0.3);
    }
  } catch {}
}

let swReg = null;
if ('serviceWorker' in navigator && location.protocol === 'https:') {
  navigator.serviceWorker.register('sw.js').then(r => { swReg = r; }).catch(() => {});
}
async function notify(title, body, urgent) {
  try {
    if (!('Notification' in window) || Notification.permission !== 'granted') return;
    const opts = { body, tag: title, renotify: true, requireInteraction: !!urgent, icon: 'icon-192.png' };
    if (swReg) await swReg.showNotification(title, opts);
    else new Notification(title, opts);
  } catch {}
}

function raise(kind, title, body, level) {
  // level: 'urgent' (red), 'warn', 'info'
  if (!S.opts[kind]) return;
  const box = document.createElement('div');
  box.className = 'alert ' + (level === 'urgent' ? '' : level);
  box.innerHTML = `<div>${esc(title)}<small>${esc(body)} · ${esc(fmtTime(Date.now()))}</small></div><button type="button">Dismiss</button>`;
  box.querySelector('button').addEventListener('click', () => box.remove());
  $('alerts').prepend(box);
  while ($('alerts').children.length > 6) $('alerts').lastChild.remove();
  beep(level === 'urgent');
  if (navigator.vibrate) try { navigator.vibrate(level === 'urgent' ? [300, 150, 300, 150, 300] : 200); } catch {}
  notify(title, body, level === 'urgent');
}

// ---------- map ----------
let map = null, layers = {};
function planeIcon(tail, status, trk) {
  const col = status === 'air' ? '#0f8a4b' : status === 'lost' ? '#d0202e' : '#5b6782';
  const svg = `<svg class="plane" width="34" height="34" viewBox="0 0 32 32" style="transform:rotate(${trk || 0}deg)">
    <path fill="${col}" stroke="#fff" stroke-width="1.5" d="M16 2c1.2 0 2 1.2 2 2.6V12l10 5.5v3l-10-2.6v6.3l3.4 2.6v2.4L16 28l-5.4 1.2v-2.4l3.4-2.6v-6.3L4 20.5v-3L14 12V4.6C14 3.2 14.8 2 16 2z"/></svg>`;
  return L.divIcon({ html: svg, className: '', iconSize: [34, 34], iconAnchor: [17, 17] });
}
function initMap() {
  if (!window.L) { $('map').innerHTML = '<p style="padding:16px">Map could not load. Status above still updates.</p>'; return; }
  map = L.map('map', { zoomControl: true, attributionControl: true }).setView([39.5, -98.35], 4);
  // Esri basemaps: no key needed and they load from a local file too.
  // (OpenStreetMap's servers block local files; CARTO now needs an API key.)
  const esri = (name, attr) => L.tileLayer(`https://server.arcgisonline.com/ArcGIS/rest/services/${name}/MapServer/tile/{z}/{y}/{x}`, { maxZoom: 19, attribution: attr });
  const streets = esri('World_Street_Map', 'Tiles &copy; Esri');
  const sat = esri('World_Imagery', 'Imagery &copy; Esri, Maxar, Earthstar Geographics');
  streets.addTo(map);
  L.control.layers({ Map: streets, Satellite: sat }, null, { position: 'topright' }).addTo(map);
}
function drawMap(tail) {
  if (!map) return;
  const r = R[tail], last = S.last[tail];
  const pos = r && r.ac && typeof r.ac.lat === 'number' ? [r.ac.lat, r.ac.lon] : last && typeof last.lat === 'number' ? [last.lat, last.lon] : null;
  const st = (r && r.status) || 'off';
  let ly = layers[tail];
  if (!pos) { if (ly) { ly.m.remove(); ly.t.remove(); delete layers[tail]; } return; }
  if (!ly) {
    ly = layers[tail] = {
      m: L.marker(pos, { icon: planeIcon(tail, st, r?.ac?.track) }).addTo(map)
        .bindTooltip(tail, { permanent: true, direction: 'right', offset: [14, 0], className: 'plane-lbl' }),
      t: L.polyline([], { color: '#1f5fd6', weight: 3, opacity: .8 }).addTo(map),
    };
    setTimeout(fitAll, 0);   // zoom to aircraft the first time each one appears
  }
  ly.m.setLatLng(pos).setIcon(planeIcon(tail, st, r?.ac?.track));
  ly.t.setLatLngs((r && r.trail) || []);
}
function fitAll() {
  if (!map) return;
  const pts = Object.values(layers).map(l => l.m.getLatLng());
  if (pts.length === 1) map.setView(pts[0], 10);
  else if (pts.length > 1) map.fitBounds(L.latLngBounds(pts).pad(0.3));
}

// ---------- cards ----------
const cards = {};
function buildCards() {
  $('cards').innerHTML = '';
  for (const k in cards) delete cards[k];
  const tpl = $('card-t');
  for (const tail of S.tails) {
    const el = tpl.content.firstElementChild.cloneNode(true);
    el.querySelector('.tail').textContent = tail;
    const inp = el.querySelector('.ret-in');
    inp.id = 'ret-' + tail;
    el.querySelector('.ret-l').htmlFor = inp.id;
    if (S.returns[tail]) {
      const d = new Date(S.returns[tail]);
      inp.value = `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
    }
    el.querySelector('.ret-set').addEventListener('click', () => setReturn(tail, inp.value));
    el.querySelector('.ret-clr').addEventListener('click', () => { delete S.returns[tail]; inp.value = ''; if (R[tail]) R[tail].overdueAlerted = 0; persist(); render(); tellMonitor({ t: 'ret', tail, at: null }); });
    el.querySelector('.go-map').addEventListener('click', () => {
      const ly = layers[tail];
      if (ly && map) { map.setView(ly.m.getLatLng(), 11); $('map').scrollIntoView({ behavior: 'smooth', block: 'center' }); }
    });
    el.querySelector('.ack').addEventListener('click', () => {
      if (R[tail]) { R[tail].status = 'off'; R[tail].ackAt = Date.now(); }
      S.last[tail] = Object.assign({}, S.last[tail], { status: 'off' });
      persist(); render();
      tellMonitor({ t: 'ack', tail });
    });
    $('cards').append(el);
    cards[tail] = el;
    R[tail] = R[tail] || { ac: null, status: (S.last[tail] && S.last[tail].status) || null, trail: [] };
  }
}
function setReturn(tail, hhmm) {
  if (!hhmm) return;
  const [h, m] = hhmm.split(':').map(Number);
  const d = new Date(); d.setHours(h, m, 0, 0);
  // A time well before now means tomorrow (e.g. set at 23:00 for 01:30).
  if (d.getTime() < Date.now() - 6 * 3600e3) d.setDate(d.getDate() + 1);
  S.returns[tail] = d.getTime();
  if (R[tail]) R[tail].overdueAlerted = 0;
  persist(); render();
  tellMonitor({ t: 'ret', tail, at: d.getTime() });
}

const LABEL = { air: 'Airborne', ground: 'On ground', off: 'Not transmitting', lost: 'Signal lost', landed: 'Probably landed' };
function render() {
  let nAir = 0, nAlert = 0;
  for (const tail of S.tails) {
    const el = cards[tail]; if (!el) continue;
    const r = R[tail] || {}, ac = r.ac, last = S.last[tail] || {};
    const st = r.status || 'off';
    const ret = S.returns[tail];
    const overdue = ret && Date.now() > ret && (st === 'air' || st === 'lost');
    const emerg = ac && ['7500', '7600', '7700'].includes(ac.squawk);
    if (st === 'air') nAir++;
    if (st === 'lost' || overdue || emerg) nAlert++;
    el.className = 'card ' + st + (overdue ? ' overdue' : '') + (emerg ? ' emerg' : '');
    el.querySelector('.pill').textContent = emerg ? `Squawk ${ac.squawk}` : overdue ? 'Overdue' : LABEL[st];
    el.querySelector('.type').textContent = [ac?.t || last.type, ac?.flight?.trim() && ac.flight.trim() !== tail ? 'Callsign ' + ac.flight.trim() : ''].filter(Boolean).join(' · ') || ' ';
    const show = ac || (st === 'lost' || st === 'landed' ? last : null);
    const alt = show ? (show.alt_baro === 'ground' ? 'GND' : typeof show.alt_baro === 'number' ? show.alt_baro.toLocaleString() + ' ft' : typeof show.alt === 'number' ? show.alt.toLocaleString() + ' ft' : '--') : '--';
    el.querySelector('.s-alt').textContent = alt;
    el.querySelector('.s-gs').textContent = ac && typeof ac.gs === 'number' ? Math.round(ac.gs) + ' kt' : '--';
    el.querySelector('.s-trk').textContent = ac && typeof ac.track === 'number' ? String(Math.round(ac.track)).padStart(3, '0') + '°' : '--';
    const vs = ac ? (ac.baro_rate ?? ac.geom_rate) : null;
    el.querySelector('.s-vs').textContent = typeof vs === 'number' ? (vs > 0 ? '+' : '') + Math.round(vs / 10) * 10 + ' fpm' : '--';
    let seen = '';
    if (ac) seen = `Live data, updated ${ago(Date.now() - (ac.seen || 0) * 1000)}. Squawk ${ac.squawk || 'n/a'}.`;
    else if (st === 'lost') seen = `No data since ${fmtTime(last.at)} (${ago(last.at)}). Last known ${typeof last.alt === 'number' ? last.alt.toLocaleString() + ' ft' : ''} near the map marker.`;
    else if (st === 'air' && last.at) seen = `No signal since ${fmtTime(last.at)} (${ago(last.at)}). Signal lost alert goes out after ${LOST_MIN} min.`;
    else if (st === 'landed') seen = `Signal dropped at ${fmtTime(last.at)} (${ago(last.at)}) while descending near ${last.field?.name || 'an airport'}. Probably a normal landing, not confirmed.`;
    else if (last.at) seen = `Last seen ${ago(last.at)}${last.status === 'ground' ? ' on the ground' : ''}.`;
    else if (r.watched === false) seen = 'Not watched by the flight monitor. Ask to add this tail to monitor/config.json.';
    else seen = 'No recent ADS-B data.';
    el.querySelector('.seen').textContent = seen;
    el.querySelector('.ack').hidden = st !== 'lost' && st !== 'landed';
    const msg = el.querySelector('.ret-msg');
    msg.className = 'ret-msg' + (overdue ? ' late' : '');
    if (!ret) msg.textContent = 'No return time set.';
    else if (overdue) msg.textContent = `Overdue by ${Math.round((Date.now() - ret) / 60000)} min (expected ${fmtTime(ret)}).`;
    else if (Date.now() > ret && st === 'landed') msg.textContent = `Return time ${fmtTime(ret)} has passed. Landing not confirmed.`;
    else if (Date.now() > ret) msg.textContent = `Return time ${fmtTime(ret)} has passed. Aircraft is ${LABEL[st].toLowerCase()}.`;
    else msg.textContent = `Expected back by ${fmtTime(ret)}, in ${Math.round((ret - Date.now()) / 60000)} min.`;
    drawMap(tail);
  }
  const n = S.tails.length;
  $('summary').textContent = `${nAir} of ${n} airborne` + (nAlert ? ` · ${nAlert} need${nAlert === 1 ? 's' : ''} attention` : '');
  document.title = (nAlert ? '⚠ ' : '') + `${nAir}/${n} airborne · FRO board`;
  if (lastPoll) {
    const stale = Date.now() - lastPoll > STALE_MS;
    $('updated').textContent = (stale ? 'Monitor last checked ' : 'Checked ') + ago(lastPoll)
      + (stale ? '. Data may be out of date.' : '') + (feedOk ? '' : ' Monitor cannot reach ADS-B data.');
    $('updated').classList.toggle('stale', stale || !feedOk);
  }
}

// ---------- polling ----------
function update(tail, st, checkedAt) {
  const r = R[tail];
  const prev = r.status;           // null on first load with no history
  const now = Date.now();
  let next = st ? (st.status || 'off') : 'off';
  // FRO tapped "Confirm down safe": ignore the monitor's lost or probably-landed state until it catches up.
  if ((next === 'lost' || next === 'landed') && r.ackAt && (st.at || 0) < r.ackAt) next = 'off';
  r.watched = !!st;
  if (st && st.live) {
    const ac = r.ac = {
      alt_baro: st.alt_baro, gs: st.gs, track: st.track, baro_rate: st.vs, squawk: st.squawk,
      flight: st.flight, t: st.type, lat: st.lat, lon: st.lon, seen: Math.max(0, (now - st.at) / 1000),
    };
    if (typeof ac.lat === 'number') {
      const t = r.trail, p = [ac.lat, ac.lon];
      if (!t.length || t[t.length - 1][0] !== p[0] || t[t.length - 1][1] !== p[1]) t.push(p);
      if (t.length > 400) t.shift();
    }
    if (['7500', '7600', '7700'].includes(ac.squawk)) {
      if (r.squawkAlerted !== ac.squawk) raise('squawk', `${tail} squawking ${ac.squawk}`, `${ac.alt_baro} ft, ${Math.round(ac.gs || 0)} kt`, 'urgent');
      r.squawkAlerted = ac.squawk;
    } else r.squawkAlerted = null;
  } else r.ac = null;
  if (st) S.last[tail] = { status: next, at: st.at, type: st.type, lat: st.lat, lon: st.lon, alt: st.alt, field: st.field };

  if (prev && prev !== next) {
    if (next === 'air' && (prev === 'ground' || prev === 'off' || prev === 'landed')) raise('takeoff', `${tail} is airborne`, S.returns[tail] ? `Expected back ${fmtTime(S.returns[tail])}` : 'No return time set', 'info');
    if (next === 'ground' && (prev === 'air' || prev === 'lost')) raise('landing', `${tail} landed`, prev === 'lost' ? 'Signal regained on the ground' : 'On the ground', 'info');
    if (next === 'ground' && prev === 'landed') raise('landing', `${tail} landing confirmed`, 'Signal picked up on the ground', 'info');
    if (next === 'landed') raise('landing', `${tail} probably landed`, `Signal dropped near ${st.field?.code || 'an airport'} while descending. Not confirmed.`, 'info');
    if (next === 'air' && prev === 'lost') raise('lost', `${tail} signal regained`, 'Airborne again on ADS-B', 'info');
    if (next === 'lost') raise('lost', `${tail} signal lost`, `No ADS-B data for ${LOST_MIN}+ min while airborne. Last seen ${fmtTime(st.at)}.`, 'urgent');
  }
  r.status = next;
  S.last[tail] = Object.assign({}, S.last[tail], { status: next });

  // Overdue check: once when it first goes overdue, then every 15 minutes.
  const ret = S.returns[tail];
  if (ret && now > ret && (next === 'air' || next === 'lost')) {
    if (!r.overdueAlerted || now - r.overdueAlerted > 15 * 60000) {
      raise('overdue', `${tail} is overdue`, `Expected back ${fmtTime(ret)}, still ${LABEL[next].toLowerCase()}`, 'urgent');
      r.overdueAlerted = now;
    }
  }
}

let feedOk = true;
async function poll() {
  if (polling) return;
  polling = true;
  const data = await fetchStatus();
  polling = false;
  if (data && data.tails) {
    lastPoll = data.checked_at || 0;
    feedOk = data.feed_ok !== false;
    for (const tail of S.tails) update(tail, data.tails[tail], lastPoll);
    $('source').textContent = 'Board data comes from the background flight monitor, which reads adsb.lol.';
    persist();
  } else {
    $('updated').textContent = 'Cannot reach the flight monitor, retrying';
  }
  render();
}

// ---------- settings ----------
function fillSettings() {
  $('tails').value = S.tails.join('\n');
  for (const k of Object.keys(S.opts)) { const c = $('o-' + k); if (c) c.checked = !!S.opts[k]; }
  showPerm();
}
function showPerm() {
  const p = 'Notification' in window ? Notification.permission : 'unsupported';
  $('enable-state').textContent = p === 'granted' ? 'Notifications are on for this device.'
    : p === 'denied' ? 'Notifications are blocked in this browser\'s settings. Sound and on-screen alerts still work.'
    : p === 'unsupported' ? 'This browser cannot show notifications here. Sound and on-screen alerts still work.'
    : 'Tap the button to allow notifications and sound.';
}
$('enable').addEventListener('click', async () => {
  try { audioCtx = audioCtx || new (window.AudioContext || window.webkitAudioContext)(); await audioCtx.resume(); } catch {}
  try { if ('Notification' in window && Notification.permission === 'default') await Notification.requestPermission(); } catch {}
  showPerm();
  beep(false);
});
for (const k of Object.keys(S.opts)) {
  const c = $('o-' + k);
  if (c) c.addEventListener('change', () => { S.opts[k] = c.checked; persist(); if (k === 'wake') wake(); });
}
$('save').addEventListener('click', () => {
  const t = [...new Set($('tails').value.toUpperCase().split(/[\s,]+/).map(s => s.trim()).filter(s => /^[A-Z0-9-]{2,8}$/.test(s)))];
  if (t.length) S.tails = t;
  persist(); fillSettings(); buildCards(); render(); poll();
  $('save-state').textContent = 'Saved.';
});
$('test').addEventListener('click', () => {
  const was = S.opts.takeoff; S.opts.takeoff = true;
  raise('takeoff', 'Test alert', 'This is what an alert looks like', 'urgent');
  S.opts.takeoff = was;
});
$('refresh').addEventListener('click', poll);
$('fit').addEventListener('click', fitAll);

let wakeLock = null;
async function wake() {
  try {
    if (S.opts.wake && 'wakeLock' in navigator && document.visibilityState === 'visible') wakeLock = await navigator.wakeLock.request('screen');
    else if (!S.opts.wake && wakeLock) { await wakeLock.release(); wakeLock = null; }
  } catch {}
}
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible') { wake(); if (Date.now() - lastPoll > 10000) poll(); }
});

// ---------- start ----------
fillSettings();
initMap();
buildCards();
render();
syncReturns();
poll().then(fitAll);
setInterval(poll, POLL_MS);
setInterval(render, 15000);   // keep "x min ago" and countdowns fresh
wake();
}
