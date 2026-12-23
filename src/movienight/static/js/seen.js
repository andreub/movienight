// "Seen it": marks a film as already watched (stored here, not on Letterboxd). Optimistic: every control for the
// same film flips at once through a window event and rolls back with a toast if the server refuses.
import { api } from './api.js';
import { h, icon, toast } from './dom.js';
import { seenMsg, unseenMsg } from './messages.js';
import { voteOf, announceVote, rememberVote, LOVE } from './vote.js';
import { t } from './i18n.js';
import { TV } from './tvnav.js';

// "Open in Letterboxd" for the toast of a new seen mark: the film's page there, to log it by hand (nothing is
// written to Letterboxd from here; Setup's CSV export does it in bulk). Only for films with a TMDB id that
// Letterboxd does not have as watched, and not in the TV app, which has no browser to open it in.
// Returns a toast `extra` (or null); `also` is another extra to show beside it (Tonight's quick votes).
export function lbLinkExtra(m, also = null) {
  const wanted = !TV && m?.letterboxd_url && !m.lb_watched && !m.seen_via?.includes('letterboxd');
  if (!wanted) return also;
  return (close) => h('div', { class: 'toast__extras' }, also ? also(close) : null,
    h('a', { class: 'toast__link', href: m.letterboxd_url, target: '_blank', rel: 'noopener', onclick: close },
      t('toast.openLetterboxd'), icon('external', 'icon--end')));
}

// The four "seen it" verdicts ("Seen these?", Complete's film panel): value = the vote stored with the mark.
export const OUTCOMES = [
  { key: 'down', vote: -1, icon: 'thumbdown', label: t('outcome.down'), short: t('outcome.down.short') },
  { key: 'seen', vote: 0, icon: 'check', label: t('outcome.seen'), short: t('outcome.seen.short') },
  { key: 'up', vote: 1, icon: 'thumbup', label: t('outcome.up'), short: t('outcome.up.short') },
  { key: 'love', vote: LOVE, icon: 'heart', label: t('outcome.love'), short: t('outcome.love.short') },
];

const states = new Map(); // last known state per film, so re-rendered controls agree with what the user just did

export function isSeen(movie) {
  return states.has(movie.id) ? states.get(movie.id) : Boolean(movie.seen_here);
}

// `was` is the state before this change, so listeners can tell a real flip from a repeat.
// Fired once the server has accepted a change, for views that react only to confirmed marks.
// `vote`/`previousVote` are set only when the vote was saved in the same request, so Undo can restore it.
function saved(movie, seen, source, was, extra = {}) {
  window.dispatchEvent(new CustomEvent('movienight:seen-saved', { detail: { id: movie.id, movie, seen, was, source, ...extra } }));
}

// A change saved elsewhere (Complete's TMDB-id panel) for library film `id`: the remembered state and vote follow
// it, so they do not override the fresh server data the next time a card or sheet for that film is drawn.
export function rememberSeen(id, seen, vote) {
  states.set(id, seen);
  rememberVote(id, vote);
}

function announce(id, seen, source, was) {
  states.set(id, seen);
  window.dispatchEvent(new CustomEvent('movienight:seen', { detail: { id, seen, was, source } }));
}

export async function setSeen(movie, seen, source = '') {
  const before = isSeen(movie);
  announce(movie.id, seen, source, before);
  try {
    await api.seen(movie.id, seen);
    movie.seen_here = seen;
    saved(movie, seen, source, before);
    return true;
  } catch (err) {
    announce(movie.id, before, source, seen);
    toast(err.detail || t('error.save'));
    return false;
  }
}

// Seen + vote in one request (one transaction on the server). Both flip at once and both roll back on failure,
// so a half state is never shown as saved. `vote` 0 clears the vote; unmarking passes seen=false, vote=0.
export async function setSeenVote(movie, seen, vote, source = '') {
  const before = { seen: isSeen(movie), vote: voteOf(movie) };
  announce(movie.id, seen, source, before.seen);
  announceVote(movie.id, vote);
  try {
    await api.seen(movie.id, seen, vote);
    movie.seen_here = seen;
    movie.my_vote = vote || null;
    saved(movie, seen, source, before.seen, { vote, previousVote: before.vote });
    return true;
  } catch (err) {
    announce(movie.id, before.seen, source, seen);
    announceVote(movie.id, before.vote);
    toast(err.detail || t('error.save'));
    return false;
  }
}

// Compact round toggle for poster cards. Never opens the card.
export function seenToggle(movie) {
  let seen = isSeen(movie);
  const btn = h('button', {
    type: 'button', class: 'seenbtn', 'aria-label': t('seen.aria', { title: movie.title }), title: seen ? t('seen.undoTip') : t('common.seenIt'),
    onclick: async (e) => {
      e.stopPropagation();
      const next = !seen;
      if (!(await setSeen(movie, next, 'card'))) return;
      // The card only dims, so say what happened (and offer the way back) instead of staying silent.
      const extra = next ? lbLinkExtra(movie) : null;
      toast(next ? seenMsg(movie) : unseenMsg(movie), {
        timeout: extra ? 6000 : 4000,
        extra,
        action: { label: t('common.undo'), run: () => setSeen(movie, !next, 'undo') },
      });
    },
  }, icon('eye'));
  const paint = () => {
    btn.setAttribute('aria-pressed', String(seen));
    btn.title = seen ? t('seen.undoTip') : t('common.seenIt');
  };
  function onEvent(e) {
    if (!btn.isConnected && !btn.dataset.fresh) { window.removeEventListener('movienight:seen', onEvent); return; }
    if (e.detail.id === movie.id) { seen = e.detail.seen; paint(); }
  }
  btn.dataset.fresh = '1';
  setTimeout(() => delete btn.dataset.fresh, 0);
  window.addEventListener('movienight:seen', onEvent);
  paint();
  return btn;
}
