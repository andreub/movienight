import { t, lang } from './i18n.js';
import { errorText } from './labels.js';

// HTTP layer. With ?mock=1 (or ?mock=fresh for a first-run setup) requests are
// answered by /static/mock.js instead of the server.

const MOCK = new URLSearchParams(location.search).get('mock');
let mock = null;
let redirected = false;

// A 401 from /api means the login session ended: go to /login once, and come back here afterwards.
function sessionEnded(status) {
  if (status !== 401 || MOCK || redirected) return false;
  redirected = true;
  location.assign(`/login?next=${encodeURIComponent(location.pathname + location.search + location.hash)}`);
  return true;
}

// The page's own version is embedded in index.html (server-rendered). The server stamps /api responses with its
// current one; the first different value means a deploy happened since this page loaded. Missing/unfilled
// values (old server, proxy, mock mode, static preview) disable the check.
const PAGE_VERSION = (() => {
  const v = document.querySelector('meta[name="movienight-version"]')?.content || '';
  return v && !v.startsWith('__') ? v : '';
})();
let announcedVersion = null;

export function checkVersion(headerValue, announce = announceNewVersion) {
  if (MOCK || !PAGE_VERSION || !headerValue || headerValue === PAGE_VERSION || headerValue === announcedVersion) return;
  announcedVersion = headerValue;
  announce();
}

function announceNewVersion() {
  import('/static/js/dom.js').then(({ toast }) => toast(t('version.new'), {
    timeout: 0,
    action: { label: t('version.reload'), run: () => location.reload() },
  })).catch(() => {});
}

export class ApiError extends Error {
  constructor(status, detail, code) {
    super(detail);
    this.status = status;
    this.code = code;
    this.detail = detail;
  }
}

function query(params = {}) {
  const qs = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    for (const v of [].concat(value)) {
      if (v == null || v === '' || v === false) continue;
      qs.append(key, String(v));
    }
  }
  const s = qs.toString();
  return s ? `?${s}` : '';
}

function detailOf(data, status) {
  if (data?.code) return errorText(data);
  const d = data?.detail;
  if (typeof d === 'string') return d;
  if (Array.isArray(d)) return d.map((x) => x.msg || JSON.stringify(x)).join('; ');
  return t('error.server', { status });
}

async function request(method, path, { params, json, form } = {}) {
  if (MOCK) {
    mock ??= await import('/static/mock.js');
    const res = await mock.handle(method, path, params || {}, json ?? form, MOCK);
    if (res.status >= 400) throw new ApiError(res.status, detailOf(res.body, res.status), res.body?.code);
    return res.body;
  }
  let res;
  try {
    res = await fetch(path + query(params), {
      method,
      headers: { ...(json ? { 'Content-Type': 'application/json' } : {}), 'X-MovieNight-Lang': lang },
      body: json ? JSON.stringify(json) : form,
    });
  } catch {
    throw new ApiError(0, t('error.offline'));
  }
  checkVersion(res.headers.get('X-MovieNight-Version'));
  const data = await res.json().catch(() => null);
  if (!res.ok) {
    sessionEnded(res.status);
    throw new ApiError(res.status, detailOf(data, res.status), data?.code);
  }
  return data;
}

export const api = {
  status: () => request('GET', '/api/status'),
  moods: () => request('GET', '/api/moods'),
  eras: (params) => request('GET', '/api/eras', { params }),
  tags: () => request('GET', '/api/tags'),
  pick: (params) => request('GET', '/api/pick', { params }),
  recommendations: (params) => request('GET', '/api/recommendations', { params }),
  movie: (id) => request('GET', `/api/movies/${id}`),
  // any film by TMDB id, in the library or not (Complete); seen + optional vote stored as `tmdb:<id>`
  film: (tmdbId) => request('GET', `/api/films/${tmdbId}`),
  filmSeen: (tmdbId, seen, vote) => request('POST', `/api/films/${tmdbId}/seen`, { json: vote === undefined ? { seen } : { seen, vote } }),
  completions: (params) => request('GET', '/api/completions', { params }),
  completion: (key) => request('GET', `/api/completions/${encodeURIComponent(key)}`),
  hideCompletion: (key) => request('POST', `/api/completions/${encodeURIComponent(key)}/hide`),
  unhideCompletion: (key) => request('DELETE', `/api/completions/${encodeURIComponent(key)}/hide`),
  // Seerr: this user's account link ({enabled, connected, expired, name}), connecting it (Plex: {url} to open;
  // Jellyfin: {id, code, url}, then poll the id), disconnecting it; then (connected users only) request states by TMDB id, and a request.
  // 409 = not connected or the Seerr session expired (Reconnect), 403 = the account may not request.
  seerrAccount: () => request('GET', '/api/seerr/status'),
  seerrConnect: () => request('POST', '/api/seerr/connect'),
  seerrConnectPoll: (id) => request('GET', `/api/seerr/connect/${encodeURIComponent(id)}`),
  seerrDisconnect: () => request('DELETE', '/api/seerr/session'),
  seerrStatuses: (ids) => request('GET', '/api/seerr/statuses', { params: { tmdb: ids.join(',') } }),
  seerrRequest: (tmdbId) => request('POST', `/api/seerr/request/${tmdbId}`),
  seerrRequests: (tmdbIds) => request('POST', '/api/seerr/requests', { json: { tmdb_ids: tmdbIds } }),
  dismiss: (id, days) => request('POST', `/api/movies/${id}/dismiss`, { json: { days } }),
  undismiss: (id) => request('DELETE', `/api/movies/${id}/dismiss`),
  profile: () => request('GET', '/api/profile'),
  feedback: (id, vote) => request('POST', `/api/movies/${id}/feedback`, { json: { vote } }),
  // `vote` (optional): also set the vote in the same request (2 love, 1 up, -1 down, 0 clears it).
  seen: (id, seen, vote) => request('POST', `/api/movies/${id}/seen`, { json: vote === undefined ? { seen } : { seen, vote } }),
  seenCandidates: (params) => request('GET', '/api/seen-candidates', { params }),
  seenMarked: (params) => request('GET', '/api/seen-marked', { params }),
  feedbackSummary: () => request('GET', '/api/feedback'),
  // AI taste patterns (off unless MOVIENIGHT_AI_TASTE is set): {enabled, reason, patterns, patterns_at, validation, in_use}
  aiTaste: () => request('GET', '/api/ai-taste'),
  dismissAiPattern: (id) => request('POST', `/api/ai-taste/patterns/${encodeURIComponent(id)}/dismiss`),
  me: () => request('GET', '/api/me'),
  chatStatus: () => request('GET', '/api/chat/status'),
  plexPin: () => request('POST', '/api/plex/pin'),
  plexPinCheck: (id) => request('GET', `/api/plex/pin/${id}`),
  plexLogout: () => request('POST', '/api/plex/logout'),
  jellyfinCode: () => request('POST', '/api/jellyfin/code'),
  jellyfinCodeCheck: (id) => request('GET', `/api/jellyfin/code/${encodeURIComponent(id)}`),
  jellyfinLogout: () => request('POST', '/api/jellyfin/logout'),
  plexServer: (id, enabled) => request('PUT', `/api/plex/servers/${encodeURIComponent(id)}`, { json: { enabled } }),
  players: () => request('GET', '/api/players'),
  play: (player_id, server_id, rating_key) => request('POST', '/api/play', { json: { player_id, server_id, rating_key } }),
  sync: (what = 'all') => request('POST', '/api/sync', { json: { what } }),
  letterboxdUser: (username) => request('PUT', '/api/letterboxd/user', { json: { username } }),
  letterboxdImport: (file) => {
    const form = new FormData();
    form.append('file', file);
    return request('POST', '/api/letterboxd/import', { form });
  },
  // Seen marks to Letterboxd (a CSV for letterboxd.com/import): {mode, love, up, down, summary}; `all` counts
  // films from earlier exports too.
  lbExportSettings: (all) => request('GET', '/api/letterboxd/export-settings', { params: { all: all ? 1 : null } }),
  saveLbExportSettings: (s, all) => request('PUT', '/api/letterboxd/export-settings', { json: s, params: { all: all ? 1 : null } }),
  // The CSV (or a ZIP of parts) as {blob, filename}, built with `settings` (the mode and stars the page shows).
  // A POST, fetched rather than linked: "nothing new" (404) is a toast, not a page of JSON, and the films in the
  // file are recorded as sent, so the next default export leaves them out.
  lbExport: async (all, settings = {}) => {
    if (MOCK) throw new ApiError(404, errorText({ code: 'lbExport.empty' }), 'lbExport.empty');
    let res;
    try {
      res = await fetch('/api/letterboxd/export', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-MovieNight-Lang': lang },
        body: JSON.stringify({ ...settings, all: Boolean(all) }),
      });
    } catch {
      throw new ApiError(0, t('error.offline'));
    }
    if (!res.ok) {
      const data = await res.json().catch(() => null);
      sessionEnded(res.status);
      throw new ApiError(res.status, detailOf(data, res.status), data?.code);
    }
    const name = /filename=([^;]+)/.exec(res.headers.get('Content-Disposition') || '')?.[1] || 'movienight-letterboxd.csv';
    return { blob: await res.blob(), filename: name.trim() };
  },
};

let moodsPromise = null;
export function getMoods() {
  moodsPromise ??= api.moods().catch((e) => { moodsPromise = null; throw e; });
  return moodsPromise;
}

// Eras with a film left to suggest under the given filters: never cached, seen/hidden films change it.
export function getEras(params) { return api.eras(params); }

// Letterboxd tags that can steer picks, fetched once. Any failure means "no tag chips".
let tagsPromise = null;
export function getTags() {
  tagsPromise ??= api.tags().then((r) => r?.families || []).catch(() => { tagsPromise = null; return []; });
  return tagsPromise;
}

// Players the media server can start a film on (Cast TVs for Plex, open Jellyfin apps), fetched once per page load. Any failure means "none".
// `maxAge` (ms) refetches an older list: Jellyfin apps come and go, Cast TVs do not (they keep the default).
let playersPromise = null;
let playersAt = 0;
export function getPlayers({ maxAge = Infinity } = {}) {
  if (playersPromise && Date.now() - playersAt > maxAge) playersPromise = null;
  if (!playersPromise) {
    playersAt = Date.now();
    playersPromise = api.players().then((r) => (Array.isArray(r) ? r : [])).catch(() => []);
  }
  return playersPromise;
}

// AI chat availability, fetched once. Any failure (old backend, network) counts as "off".
let chatPromise = null;
export function getChatStatus() {
  chatPromise ??= api.chatStatus().then((s) => ({ ...s, enabled: Boolean(s?.enabled), model: s?.model || '' })).catch(() => ({ enabled: false, model: '' }));
  return chatPromise;
}

function parseSse(raw) {
  let event = 'message';
  const data = [];
  for (const line of raw.split('\n')) {
    if (!line || line.startsWith(':')) continue;
    const i = line.indexOf(':');
    const field = i < 0 ? line : line.slice(0, i);
    const value = i < 0 ? '' : line.slice(i + 1).replace(/^ /, '');
    if (field === 'event') event = value;
    else if (field === 'data') data.push(value);
  }
  if (!data.length) return null;
  try { return { event, data: JSON.parse(data.join('\n')) }; } catch { return null; }
}

// POST /api/chat as a stream of { event, data }. fetch + ReadableStream because EventSource cannot POST.
export async function* chatStream(messages, signal) {
  if (MOCK) {
    mock ??= await import('/static/mock.js');
    yield* mock.chatStream(messages, signal);
    return;
  }
  let res;
  try {
    res = await fetch('/api/chat', {
      method: 'POST', signal,
      headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream', 'X-MovieNight-Lang': lang },
      body: JSON.stringify({ messages }),
    });
  } catch (e) {
    if (e.name === 'AbortError') throw e;
    throw new ApiError(0, t('error.offline'));
  }
  checkVersion(res.headers.get('X-MovieNight-Version'));
  if (!res.ok) {
    sessionEnded(res.status);
    const data = await res.json().catch(() => null);
    throw new ApiError(res.status, detailOf(data, res.status), data?.code);
  }
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buf = '';
  try {
    for (;;) {
      const { value, done } = await reader.read();
      buf += decoder.decode(value, { stream: !done });
      buf = buf.replace(/\r\n/g, '\n');
      let i;
      while ((i = buf.indexOf('\n\n')) >= 0) {
        const ev = parseSse(buf.slice(0, i));
        buf = buf.slice(i + 2);
        if (ev) yield ev;
      }
      if (done) break;
    }
    const last = buf.trim() ? parseSse(buf) : null;
    if (last) yield last;
  } finally {
    reader.cancel().catch(() => {});
  }
}
