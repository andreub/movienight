// Seerr (Overseerr / Jellyseerr) requests for films missing from the library, as each user's own Seerr account.
// The server must have it set up (status.features.seerr); then each user connects their account once, through
// Plex (Setup → Seerr) or, with Jellyfin, a Quick Connect code (also done at sign-in). Statuses and the Request button only show
// to a connected user; otherwise every helper here is a no-op and nothing shows.
// States: none (can be requested), requested (pending or approved in Seerr), available (Seerr has it; the
// library shows it after the next sync).
import { api } from './api.js';
import { getStatus, serverName } from './status.js';
import { h, icon, toast, quoted } from './dom.js';
import { t } from './i18n.js';
import { errorText } from './labels.js';

export const seerrEnabled = (s = getStatus()) => Boolean(s?.features?.seerr);

// ---- this user's Seerr account: { enabled, connected, expired, name }
let account = null;
let loading = null;
const listeners = new Set();
export const ACCOUNT_EVENT = 'movienight:seerr-account';

function setAccount(a) {
  account = a;
  for (const fn of listeners) fn(a);
}

export function loadSeerrAccount({ force = false } = {}) {
  if (!force && (account || loading)) return loading || Promise.resolve(account);
  loading = api.seerrAccount()
    .then((a) => { setAccount(a); return a; }, () => account)
    .finally(() => { loading = null; });
  return loading;
}

// Connected (and not expired): statuses and Request are shown.
export const seerrOn = () => Boolean(account?.enabled && account.connected);
async function ready() {
  if (!seerrEnabled() && getStatus()) return false;
  await loadSeerrAccount();
  return seerrOn();
}

// Seerr said the stored session no longer works: show Reconnect wherever the account is shown.
function expired() {
  if (account) setAccount({ ...account, connected: false, expired: true });
}

// One Jellyfin attempt at a time: its poll timer and the toast that shows the code.
let attempt = null;
let starting = false;
const TRANSIENT = new Set(['seerr.timeout', 'seerr.unreachable', 'seerr.error']);

function endAttempt() {
  const a = attempt;
  if (!a) return;
  attempt = null; // first, so the toast's onClose finds nothing left to do
  clearTimeout(a.timer);
  a.remove?.();
}

export async function connectSeerr() {
  if (starting) return;
  starting = true;
  endAttempt();
  let r;
  try {
    r = await api.seerrConnect();
  } catch (err) {
    toast(err.detail || t(serverName() === 'Jellyfin' ? 'seerr.connectFailed' : 'seerr.plexError'));
    return;
  } finally {
    starting = false;
  }
  if (!r.code && r.url) { location.assign(r.url); return; } // Plex: app.plex.tv, which sends the browser back to /api/seerr/callback
  if (!r.code) { toast(t('seerr.connectFailed')); return; }
  // Jellyfin: the user enters the code in a Jellyfin app while we poll.
  endAttempt();
  const mine = { timer: 0, remove: null };
  attempt = mine;
  const extra = (remove) => {
    mine.remove = remove;
    return r.url ? h('a', { class: 'toast__action', href: r.url, target: '_blank', rel: 'noopener', text: t('seerr.qc.open') }) : null;
  };
  // Closing the toast by hand ends the attempt.
  const onClose = () => { if (attempt === mine) { clearTimeout(mine.timer); attempt = null; } };
  toast(t('seerr.qc.enter', { code: r.code }), { timeout: 0, extra, onClose });
  const poll = async () => {
    try {
      const p = await api.seerrConnectPoll(r.id);
      if (attempt !== mine) return;
      if (p.status === 'pending') { mine.timer = setTimeout(poll, 2000); return; }
      endAttempt();
      cache.clear();
      await loadSeerrAccount({ force: true });
      toast(p.name ? t('seerr.connectedAs', { name: p.name }) : t('seerr.connected'), { timeout: 4000 });
    } catch (err) {
      if (attempt !== mine) return;
      if (err.status === 0 || TRANSIENT.has(err.code)) { mine.timer = setTimeout(poll, 2000); return; } // keep waiting
      endAttempt();
      toast(err.detail || t('seerr.connectFailed'));
    }
  };
  mine.timer = setTimeout(poll, 2000);
}

async function disconnectSeerr() {
  try {
    await api.seerrDisconnect();
  } catch (err) {
    toast(err.detail || t('seerr.disconnectError'));
    return;
  }
  cache.clear();
  setAccount({ ...account, connected: false, expired: false, name: null });
  toast(t('seerr.disconnected'), { timeout: 3000 });
}

const reconnect = { label: t('seerr.reconnect'), run: connectSeerr };

// The Seerr line in Setup: "Connect Seerr", "<name> · Disconnect" or "Session expired · Reconnect Seerr".
export function seerrAccountLine() {
  const el = h('dd', { class: 'seerr-account' });
  const paint = (a) => {
    el.replaceChildren();
    if (!a) { el.textContent = '…'; return; }
    const link = (text, onclick) => h('button', { type: 'button', class: 'linkbtn linkbtn--inline', onclick }, text);
    if (a.connected) el.append(h('span', { text: a.name || t('setup.connected') }), ' · ', link(t('seerr.disconnect'), disconnectSeerr));
    else if (a.expired) el.append(h('span', { text: t('seerr.expired') }), ' · ', link(t('seerr.reconnectSeerr'), connectSeerr));
    else el.append(link(t('seerr.connect'), connectSeerr), h('span', { text: t('seerr.connectWhy') }));
  };
  listeners.add(paint);
  paint(account);
  loadSeerrAccount();
  return el;
}

// Back from app.plex.tv: /?seerr=connected | failed. A toast, then the parameter leaves the URL.
export function seerrReturn() {
  const params = new URLSearchParams(location.search);
  const result = params.get('seerr');
  if (result !== 'connected' && result !== 'failed') return;
  params.delete('seerr');
  const qs = params.toString();
  history.replaceState(history.state, '', `${location.pathname}${qs ? `?${qs}` : ''}${location.hash}`);
  if (result === 'connected') {
    loadSeerrAccount({ force: true }).then((a) => toast(a?.name ? t('seerr.connectedAs', { name: a.name }) : t('seerr.connected'), { timeout: 4000 }));
  } else {
    toast(t('seerr.connectFailed'), { action: reconnect });
  }
}

// Seerr's own logo, for the buttons that ask it for films (decorative: the button carries the words).
export const seerrLogo = () => h('img', { class: 'seerrlogo', src: '/static/seerr.svg', alt: '', width: 24, height: 24 });

// ---- states
// The quiet chip in the panel, and the tiny badge on a Complete poster (none for `none`).
export const CHIP = { requested: t('seerr.requested'), available: t('seerr.availableSoon') };
const BADGE = { requested: t('seerr.requested'), available: t('seerr.soon') };
const TITLE = {
  requested: t('seerr.requested.title'),
  available: t('seerr.available.title'),
};

const TTL = 5 * 60e3;
const CHUNK = 200;
const cache = new Map(); // tmdb id -> { state, at }
export const REQUESTED_EVENT = 'movienight:requested';

const known = (id) => {
  const hit = cache.get(id);
  return hit && Date.now() - hit.at < TTL ? hit.state : null;
};
const remember = (id, state) => cache.set(id, { state, at: Date.now() });

// States of these films (Map id -> state), asking only for the ones not known in the last few minutes.
// Failures leave films out.
export async function seerrStatuses(ids) {
  const out = new Map();
  if (!(await ready())) return out;
  const todo = [];
  for (const id of new Set(ids.map(Number).filter((x) => x > 0))) {
    const s = known(id);
    if (s) out.set(id, s); else todo.push(id);
  }
  for (let i = 0; i < todo.length; i += CHUNK) {
    try {
      const r = await api.seerrStatuses(todo.slice(i, i + CHUNK));
      for (const [k, v] of Object.entries(r?.statuses || {})) { remember(Number(k), v); out.set(Number(k), v); }
    } catch (err) {
      if (err.status === 409) expired();
      break; // Seerr unreachable: no badges, no retries now
    }
  }
  return out;
}

export async function seerrState(id) {
  return (await seerrStatuses([id])).get(Number(id)) ?? null;
}

// Request a film; resolves to its new state, or null when Seerr refused (toasted).
export async function requestFilm(f) {
  let r;
  try {
    r = await api.seerrRequest(f.tmdb_id);
  } catch (err) {
    if (err.status === 409) {
      expired();
      toast(t('seerr.sessionExpired'), { action: reconnect });
    } else {
      toast(err.detail || t('seerr.requestError'));
    }
    return null;
  }
  remember(f.tmdb_id, r.status);
  window.dispatchEvent(new CustomEvent(REQUESTED_EVENT, { detail: { tmdb_id: f.tmdb_id, status: r.status } }));
  toast(r.status === 'available' ? t('seerr.already', { title: quoted(f) }) : t('seerr.requestedFilm', { title: quoted(f) }), { timeout: 3000 });
  return r.status;
}

// ---- several at once (a completionist group's "Request missing")
// The films of these that a request would add: not in the library, not seen, and not requested or available in
// Seerr. Empty when Seerr is not connected (nothing is asked then).
export async function missingToRequest(films) {
  const missing = films.filter((f) => f.state === 'missing');
  if (!missing.length || !(await ready())) return [];
  const states = await seerrStatuses(missing.map((f) => f.tmdb_id));
  return missing.filter((f) => (states.get(Number(f.tmdb_id)) ?? 'none') === 'none');
}

// Asks Seerr for these films as this user, in calls of BULK (the server's limit; it goes film by film and stops on
// an expired session). Toasts the outcome. Resolves to whether any film was asked for.
const BULK = 100;
export async function requestFilms(films) {
  const results = [];
  let stopped = null;
  let failed = null;
  for (let i = 0; i < films.length && !stopped && !failed; i += BULK) {
    try {
      const r = await api.seerrRequests(films.slice(i, i + BULK).map((f) => f.tmdb_id));
      results.push(...r.results);
      stopped = r.stopped;
    } catch (err) {
      if (err.status === 409) stopped = 'seerr.expired';   // not connected, or the session is gone
      else failed = err;
    }
  }
  const count = { requested: 0, skipped: 0, errors: 0, notAttempted: films.length - results.length };
  for (const x of results) {
    if (x.result === 'requested') count.requested++;
    else if (x.result === 'skipped_already_requested' || x.result === 'skipped_available') count.skipped++;
    else if (x.result === 'error') count.errors++;
    else count.notAttempted++;
    // what Seerr now has, for the badges and for the groups painted again
    const state = x.result === 'requested' ? x.status : x.result === 'skipped_available' ? 'available'
      : x.result === 'skipped_already_requested' ? 'requested' : null;
    if (state) {
      remember(x.tmdb_id, state);
      window.dispatchEvent(new CustomEvent(REQUESTED_EVENT, { detail: { tmdb_id: x.tmdb_id, status: state } }));
    }
  }
  if (stopped === 'seerr.expired') {
    expired();
    toast(t('seerr.sessionExpired'), { action: reconnect });
  } else if (stopped) {
    toast(errorText({ code: stopped, detail: '' }));
  } else if (failed) {
    toast(failed.detail || t('seerr.requestError'));
  } else {
    toast(t('seerr.bulk.summary', count), { timeout: 6000 });
  }
  return results.length > 0;
}

// The quiet chip shown in place of the Request button.
export function stateChip(state) {
  return h('span', { class: `reqchip reqchip--${state}`, title: TITLE[state] || null, role: 'status' },
    icon(state === 'available' ? 'check' : 'clock'), CHIP[state] || state);
}

// Badges on missing posters: elements carrying data-seerr="<tmdb id>" (the poster's wrapper) get a small badge
// when the film is requested or available in Seerr. Calls from many cards at once are gathered into one lookup.
let queue = new Set();
let timer = 0;
export function requestBadges(root) {
  if (!seerrEnabled() || !root) return;
  for (const el of root.querySelectorAll('[data-seerr]')) queue.add(el);
  clearTimeout(timer);
  timer = setTimeout(flush, 30);
}

async function flush() {
  const els = [...queue].filter((el) => el.isConnected);
  queue = new Set();
  if (!els.length) return;
  const states = await seerrStatuses(els.map((el) => el.dataset.seerr));
  for (const el of els) paintBadge(el, states.get(Number(el.dataset.seerr)));
}

function paintBadge(el, state) {
  el.querySelector('.cfilm__badge--req')?.remove();
  if (!BADGE[state]) return;
  el.append(h('span', { class: `cfilm__badge cfilm__badge--req cfilm__badge--${state}`, title: TITLE[state], text: BADGE[state] }));
}

// After a request from the panel: the badges of that film, wherever they are.
window.addEventListener(REQUESTED_EVENT, (e) => {
  for (const el of document.querySelectorAll(`[data-seerr="${Number(e.detail.tmdb_id)}"]`)) paintBadge(el, e.detail.status);
});
// Disconnected or expired: the badges go.
listeners.add((a) => {
  if (a?.connected) return;
  for (const el of document.querySelectorAll('.cfilm__badge--req')) el.remove();
});
