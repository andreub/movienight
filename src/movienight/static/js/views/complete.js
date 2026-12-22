// "Complete": sagas, franchises and series the user has started, discovered from what they watched, as a single
// column of roomy cards. Posters fill the card's width (CSS grid, measured with a ResizeObserver) so covers stay
// large. Sagas show the whole group in release order: seen films dimmed with a check, films in the library in
// full colour with the accent ring, missing ones greyed; any film opens its detail panel (missing and seen ones
// can be marked seen with a verdict, or unmarked), so it is clear where the
// gaps fall. When a saga does not fit in a few rows, long runs of seen films fold into a "✓ 7 seen" tile (tap
// opens it); unseen films and their neighbours always stay. "Show all" appears only if it still overflows.
// Directors, actors and canonical lists (Best Picture winners, a critics' poll: no order) list unseen films first, then the seen ones folded into one "✓ N seen" tile, with
// the photo of the person on the card. Kind chips filter both layouts. Finished and hidden groups stay folded at the bottom.
// Two layouts: this "List" and "Screen" (completetv.js, one saga per screen). A toggle in the header switches
// between them in place and the browser remembers the choice; the TV app always gets Screen, with no toggle.
// `#/complete?group=<key>` (a film's "Part of X" line) shows that group: its kind (or All) is picked for this visit,
// and the List scrolls to its card (a saga unfolded in full) with a short glow, the Screen layout opens on it.
import { api } from '../api.js';
import { go, GROUP_EVENT } from '../state.js';
import { h, fill, icon, poster, hueOf, errorBox, toast, announce, quoted } from '../dom.js';
import { TV } from '../tvnav.js';
import { mountTv } from './completetv.js';
import { seerrEnabled, requestBadges, missingToRequest, requestFilms, seerrLogo, REQUESTED_EVENT } from '../seerr.js';
import { t } from '../i18n.js';
import { groupReason } from '../labels.js';

export const title = t('tab.complete');

// The kind chips, shared with the Screen layout. A chip whose kind has no group is hidden (unless it is the current one).
export const KINDS = [
  [null, t('complete.kind.all')], ['collection', t('complete.kind.collection')], ['franchise', t('complete.kind.franchise')], ['list', t('complete.kind.list')],
  ['director', t('complete.kind.director')], ['actor', t('complete.kind.actor')],
];
export const PEOPLE = new Set(['director', 'actor']);

const KIND_KEY = 'movienight.completeKind';

// The chosen kind chip, remembered by the browser for both layouts (null = All).
export function storedKind() {
  try {
    const k = localStorage.getItem(KIND_KEY);
    return KINDS.some(([id]) => id && id === chipKind(k)) ? chipKind(k) : null;
  } catch { return null; }
}

export function storeKind(kind) {
  try { if (kind) localStorage.setItem(KIND_KEY, kind); else localStorage.removeItem(KIND_KEY); } catch { /* storage unavailable */ }
}

// How many groups a chip stands for, from the API's `counts` (All = every kind).
// Keyword-detected series ("Cornetto Trilogy") are sagas to the user: they share the Sagas chip; the user's own
// Letterboxd lists (lblist) share the Lists chip.
export const chipKind = (kind) => (kind === 'series' ? 'collection' : kind === 'lblist' ? 'list' : kind);

export function kindCount(counts, id) {
  if (!counts) return null;
  if (!id) return Object.values(counts).reduce((a, b) => a + b, 0);
  if (id === 'collection') return (counts.collection || 0) + (counts.series || 0);
  if (id === 'list') return (counts.list || 0) + (counts.lblist || 0);
  return counts[id] || 0;
}

// A director's or actor's face (TMDB w185), or their initials on a colour of their own when TMDB has none.
export function face(g, cls = '') {
  const initials = (g.name || '?').split(/\s+/).filter(Boolean).slice(0, 2).map((w) => w[0]).join('').toUpperCase();
  const gen = () => h('span', { class: 'cface__gen', style: { '--h': String(hueOf({ title: g.name })) }, text: initials });
  const wrap = h('span', { class: `cface ${cls}`.trim(), 'aria-hidden': 'true' });
  if (g.profile_url) {
    const img = h('img', { src: g.profile_url, alt: '', loading: 'lazy', decoding: 'async' });
    img.addEventListener('error', () => img.replaceWith(gen()), { once: true });
    wrap.append(img);
  } else wrap.append(gen());
  return wrap;
}

const pct = (g) => (g.total ? Math.round((g.seen / g.total) * 100) : 0);

function progress(g) {
  return h('div', { class: 'cprog' },
    h('div', {
      class: 'cprog__bar', role: 'progressbar', 'aria-valuemin': '0', 'aria-valuemax': String(g.total),
      'aria-valuenow': String(g.seen), 'aria-label': t('complete.progress.aria', { name: g.name, seen: g.seen, total: g.total }),
    }, h('span', { class: 'cprog__fill', style: { width: `${pct(g)}%` } })),
    h('span', { class: 'cprog__label' },
      h('strong', { text: String(g.seen) }), t('complete.progress.of', { total: g.total }),
      g.available ? h('span', { class: 'cprog__avail', text: ` · ${t('complete.progress.avail', { n: g.available })}` }) : null));
}

// "Request missing": a small confirm dialog (a native <dialog>, closed with Cancel, Escape or the confirm button).
// Resolves true only on the confirm button.
function confirmRequest(n, name) {
  return new Promise((resolve) => {
    const title = `complete-req-${Math.random().toString(36).slice(2, 8)}`;
    const dlg = h('dialog', { class: 'confirm', 'aria-labelledby': title },
      h('form', { method: 'dialog', class: 'confirm__body' },
        h('h2', { id: title, class: 'confirm__title', text: t('complete.requestMissing.confirm.title', { n }) }),
        h('p', { class: 'confirm__text', text: t('complete.requestMissing.confirm.text', { n, name }) }),
        h('div', { class: 'confirm__actions' },
          h('button', { type: 'submit', value: 'cancel', class: 'btn btn--ghost', text: t('common.cancel') }),
          h('button', { type: 'submit', value: 'ok', class: 'btn btn--seerr' }, seerrLogo(), t('complete.requestMissing.confirm.ok', { n })))));
    document.body.append(dlg);
    dlg.addEventListener('close', () => { resolve(dlg.returnValue === 'ok'); dlg.remove(); }, { once: true });
    dlg.showModal();
  });
}

// Seerr's logo and N: asks for the group's films a request would add (not in the library, unseen, not requested in
// Seerr). Shown only with Seerr connected and N > 0; the confirm asks first, then `onDone` runs. Call `paint()` once
// it is in the page; a request made anywhere paints it again.
export function requestButton(g, onDone) {
  let missing = [];
  const btn = h('button', { type: 'button', class: 'cgroup__req', hidden: true, onclick: async () => {
    if (!missing.length || !(await confirmRequest(missing.length, g.name))) return;
    btn.disabled = true;
    const asked = await requestFilms(missing);
    btn.disabled = false;
    if (asked) onDone?.();
    else btn.focus({ preventScroll: true }); // disabled meanwhile: it had lost the focus
  } });
  btn.paint = async () => {
    if (!seerrEnabled()) return;
    const films = await missingToRequest(g.films);
    if (!btn.isConnected) return;
    missing = films;
    btn.hidden = !films.length;
    btn.replaceChildren(seerrLogo(), h('span', { class: 'cgroup__reqn', text: String(films.length) }));
    btn.title = t('complete.requestMissing.aria', { n: films.length, name: g.name });
    btn.setAttribute('aria-label', btn.title);
  };
  return btn;
}
let repaint = 0;
window.addEventListener(REQUESTED_EVENT, () => {
  clearTimeout(repaint);
  repaint = setTimeout(() => { for (const b of document.querySelectorAll('.cgroup__req')) b.paint?.(); }, 30);
});

const STATE_LABEL = { available: t('complete.state.available'), seen: t('complete.state.seen'), missing: t('complete.state.missing') };

// Opens a film: one in the library to watch gets the full detail sheet (Play lives there); any other one (seen,
// or missing from the library) the light panel by TMDB id, to mark it seen with a verdict or undo a mark.
export function openSagaFilm(f) {
  if (f.state === 'available' && f.movie_id) go({ movie: f.movie_id });
  else go({ film: f.tmdb_id });
}

// One film tile; every one opens a panel.
function film(f) {
  const label = `${f.title}${f.year ? ` (${f.year})` : ''}, ${STATE_LABEL[f.state]}`;
  const art = h('div', { class: 'cfilm__art', 'data-seerr': f.state === 'missing' && seerrEnabled() ? String(f.tmdb_id) : null },
    poster(f, { label }),
    f.state === 'available' ? h('span', { class: 'cfilm__badge', text: t('complete.inLibrary') }) : null,
    f.state === 'seen' ? h('span', { class: 'cfilm__seen', 'aria-hidden': 'true' }, icon('check')) : null);
  return h('li', { class: `cfilm cfilm--${f.state}` },
    h('button', { type: 'button', class: 'cfilm__btn', 'aria-label': label, title: label, onclick: () => openSagaFilm(f) }, art));
}

// A run of seen films folded into one tile the size of a poster.
function foldTile(run, onOpen) {
  const ys = run.map((f) => f.year).filter(Boolean); // filmographies list seen films newest first
  const first = ys.length ? Math.min(...ys) : null;
  const last = ys.length ? Math.max(...ys) : null;
  const years = first && last ? (first === last ? String(first) : `${first}–${last}`) : '';
  return h('li', { class: 'cfilm cfilm--fold' },
    h('button', {
      type: 'button', class: 'cfold-tile', onclick: onOpen,
      'aria-label': years ? t('complete.fold.ariaYears', { n: run.length, years }) : t('complete.fold.aria', { n: run.length }),
    },
    h('span', { class: 'cfold-tile__check' }, icon('check')),
    h('span', { class: 'cfold-tile__n', text: String(run.length) }),
    h('span', { class: 'cfold-tile__label', text: t('complete.fold.seen', { n: run.length }) }),
    years ? h('span', { class: 'cfold-tile__years', text: years }) : null));
}

// The tiles of an ordered group for `cap` slots: every film when it fits; otherwise runs of seen films folded
// (keeping the neighbours of unseen films, then without them), and cut at `cap` only as a last resort.
// `open` holds the start index of runs the user unfolded; once one is open the card no longer truncates.
// `pin` (a tmdb id: the film the card's New/Recent reason names) always stays on show, even when cutting.
export function sagaLayout(films, cap, open = new Set(), pin = null) {
  const all = films.map((f, i) => ({ film: f, i }));
  if (films.length <= cap && !open.size) return { items: all, cut: 0 };
  let items = all;
  for (const neighbours of [true, false]) {
    const keep = films.map((f) => f.state !== 'seen');
    if (neighbours) films.forEach((f, i) => { if (f.state !== 'seen') { if (i > 0) keep[i - 1] = true; if (i + 1 < films.length) keep[i + 1] = true; } });
    items = [];
    let run = [];
    const flush = () => {
      if (run.length >= 2 && !open.has(run[0])) items.push({ fold: run.map((i) => films[i]), start: run[0] });
      else for (const i of run) items.push({ film: films[i], i });
      run = [];
    };
    films.forEach((f, i) => { if (keep[i]) { flush(); items.push({ film: f, i }); } else run.push(i); });
    flush();
    if (items.length <= cap || open.size) return { items, cut: 0 };
  }
  const shown = items.slice(0, cap);
  const at = items.findIndex((it) => it.film && it.film.tmdb_id === pin);
  if (at >= cap) shown[cap - 1] = items[at];
  return { items: shown, cut: items.length - cap };
}

// Unordered groups (filmographies): unseen films first (the API already ranks them), then the seen ones folded
// into one "✓ N seen" tile at the end (unfolded with `seenOpen`). When that overflows `cap`, the tile stays last
// and the unseen films are cut; once the seen ones are open, or with `all`, nothing is cut.
export function listLayout(films, cap, all = false, seenOpen = false) {
  const unseen = films.filter((f) => f.state !== 'seen').map((film) => ({ film }));
  const seen = films.filter((f) => f.state === 'seen');
  const tail = seen.length >= 2 && !seenOpen && !all ? [{ fold: seen, start: 'seen' }] : seen.map((film) => ({ film }));
  const items = [...unseen, ...tail];
  if (all || seenOpen || items.length <= cap) return { items, cut: 0 };
  const room = Math.max(1, cap - tail.length);
  return { items: [...unseen.slice(0, room), ...tail], cut: unseen.length - room };
}

// How many rows a card may fill before folding: sagas get 3 (a whole trilogy-of-trilogies fits unfolded);
// unordered groups 2, or 3 when the card is wide.
const rowsFor = (cols, ordered) => (ordered || cols >= 6 ? 3 : 2);

const LAYOUT_KEY = 'movienight.completeLayout';
const LAYOUTS = [['list', t('complete.layout.list'), 'list'], ['screen', t('complete.layout.screen'), 'screen']];

function storedLayout() {
  try { return localStorage.getItem(LAYOUT_KEY) === 'screen' ? 'screen' : 'list'; } catch { return 'list'; }
}

function storeLayout(layout) {
  try { localStorage.setItem(LAYOUT_KEY, layout); } catch { /* storage unavailable */ }
}

// The List / Screen segmented control.
function layoutToggle(layout, onPick) {
  const items = LAYOUTS.map(([value, label, glyph]) => {
    const input = h('input', {
      type: 'radio', name: 'complete-layout', value, class: 'seg__input', checked: value === layout,
      onchange: () => onPick(value),
    });
    return h('label', { class: 'seg__item' }, input, h('span', {}, icon(glyph), label));
  });
  return h('fieldset', { class: 'seg seg--small complete__layout' }, h('legend', { class: 'sr-only', text: t('complete.layout') }), items);
}

// The kind chip that lists a group, from its key ("series-357318" -> Sagas).
export const kindOfKey = (key) => chipKind(String(key || '').split('-')[0]);

export function mount(root, route) {
  if (TV) return mountTv(root, { target: route?.group }); // the Android TV app: always one saga per screen, no toggle
  let inner = null;
  function render(layout, { refocus = false } = {}) {
    inner?.destroy();
    root.replaceChildren();
    const toggle = layoutToggle(layout, (next) => { storeLayout(next); render(next, { refocus: true }); });
    const target = refocus ? null : route?.group;
    inner = layout === 'screen' ? mountTv(root, { web: true, toolbar: toggle, target }) : mountList(root, toggle, target);
    if (refocus) toggle.querySelector('input:checked')?.focus({ preventScroll: true });
  }
  render(storedLayout());
  return {
    update(route) { inner.update(route); },
    destroy() { inner.destroy(); },
  };
}

function mountList(root, toggle, group = null) {
  let kind = storedKind();
  let target = group; // a group to show once loaded (see mount)
  let shownTarget = group;
  let alive = true;
  let token = 0;
  let data = null;
  const expanded = new Set(); // keys shown in full ("Show all"), kept across reloads
  const observers = new Set();
  let renders = []; // each card's tile layout, run at once on paint so heights are final before scrolling to a group
  let requestPaints = []; // each card's "Request missing" button, once Seerr has said which films it would add
  let anchorKey = null; // the group whose film was opened last: kept in view when a mark re-sorts the list
  let anchor = null; // { key, top, y, at } taken before a refresh after a mark
  let anchorPending = false; // restore it once that refresh paints

  const chips = KINDS.map(([id, label]) => h('button', {
    type: 'button', class: 'chip chip--small', 'aria-pressed': String(id === kind), 'data-kind': id || '',
    onclick: () => { kind = id; storeKind(id); paintChips(); load(); },
  }, h('span', { text: label }), h('span', { class: 'chip__count' })));
  const list = h('ul', { class: 'cgroups' });
  const status = h('div');
  const folds = h('div', { class: 'cfolds' });

  root.append(h('div', { class: 'complete' },
    h('div', { class: 'complete__top' },
      h('div', { class: 'complete__head' }, h('h1', { class: 'page-title', text: t('tab.complete') }), toggle),
      h('p', { class: 'lede', text: t('complete.lede') }),
      h('div', { class: 'chips chips--scroll complete__kinds', role: 'group', 'aria-label': t('complete.kinds') }, chips)),
    status, list, folds));

  function paintChips() {
    for (const c of chips) {
      const id = c.dataset.kind || null;
      c.setAttribute('aria-pressed', String(id === kind));
      const n = kindCount(data?.counts, id);
      c.querySelector('.chip__count').textContent = n == null ? '' : String(n);
      c.hidden = Boolean(id) && data?.counts && !kindCount(data.counts, id) && id !== kind;
    }
  }

  function card(g) {
    const grid = h('ul', { class: 'cgrid', 'aria-label': g.ordered ? t('complete.grid.ordered', { name: g.name }) : t('complete.grid.todo', { name: g.name }) });
    const moreBtn = h('button', { type: 'button', class: 'cmore', hidden: true, onclick: () => { toggleAll(); } });
    const open = new Set();
    let cols = 0;

    const toggleAll = () => {
      if (expanded.has(g.key)) expanded.delete(g.key); else expanded.add(g.key);
      render(true);
    };

    function render(force = false) {
      const style = getComputedStyle(grid);
      const min = parseFloat(style.getPropertyValue('--tile-min')) || 112;
      const gap = parseFloat(style.columnGap) || 12;
      const width = grid.clientWidth;
      if (!width) return;
      const c = Math.max(1, Math.floor((width + gap) / (min + gap)));
      if (c === cols && !force) return;
      cols = c;
      const cap = expanded.has(g.key) ? Infinity : c * rowsFor(c, g.ordered);
      const { items, cut } = g.ordered ? sagaLayout(g.films, cap, open, g.reason_film) : listLayout(g.films, cap, expanded.has(g.key), open.has('seen'));
      fill(grid, items.map((it) => (it.fold ? foldTile(it.fold, () => { open.add(it.start); render(true); }) : film(it.film))));
      requestBadges(grid); // Seerr: requested / on its way, on missing posters
      const all = expanded.has(g.key);
      moreBtn.hidden = !cut && !all;
      moreBtn.textContent = all ? t('complete.less') : t('complete.all', { n: g.total });
      moreBtn.setAttribute('aria-expanded', String(all));
    }

    const person = PEOPLE.has(g.kind);
    const lbList = g.kind === 'lblist';

    const reqBtn = requestButton(g, () => { if (alive) load(); });
    requestPaints.push(reqBtn.paint);

    grid.addEventListener('click', () => { anchorKey = g.key; });

    const ro = new ResizeObserver(() => render());
    ro.observe(grid);
    observers.add(ro);

    renders.push(render);
    const li = h('li', { class: 'cgroup', 'data-key': g.key },
      h('div', { class: `cgroup__head${person ? ' cgroup__head--person' : ''}` },
        person ? face(g, 'cgroup__face') : null,
        person || lbList
          ? h('div', { class: 'cgroup__who' },
            h('span', { class: 'cgroup__kind', text: lbList ? t('complete.kind.lblist') : g.kind === 'director' ? t('complete.director') : t('complete.actor') }),
            h('h2', { class: 'cgroup__name', text: g.name }))
          : h('h2', { class: 'cgroup__name', text: g.name }),
        groupReason(g) ? h('span', { class: 'cgroup__why', text: groupReason(g), title: groupReason(g), 'aria-label': groupReason(g) }) : null,
        reqBtn,
        h('button', { type: 'button', class: 'cgroup__hide', 'aria-label': t('complete.hide.aria', { name: g.name }), title: t('complete.hide'), onclick: () => hide(g, li) }, icon('close'))),
      progress(g),
      grid,
      h('div', { class: 'cgroup__foot' }, moreBtn));
    return li;
  }

  function row(g, { action } = {}) {
    return h('li', { class: 'crow', 'data-key': g.key },
      h('span', { class: 'crow__icon' }, icon(g.complete ? 'trophy' : 'eyeoff')),
      h('span', { class: 'crow__name', text: g.name }),
      h('span', { class: 'crow__meta', text: g.complete ? t('complete.row.all', { n: g.total }) : t('complete.row.of', { seen: g.seen, total: g.total }) }),
      action || null);
  }

  async function hide(g, li) {
    li.classList.add('is-leaving');
    try {
      await api.hideCompletion(g.key);
    } catch (err) {
      li.classList.remove('is-leaving');
      toast(err.detail || t('complete.hide.error'));
      return;
    }
    announce(t('complete.hidden.announce', { name: g.name }));
    toast(t('complete.hidden', { name: quoted({ title: g.name }) }), {
      action: { label: t('common.undo'), run: () => api.unhideCompletion(g.key).then(load).catch((e) => toast(e.detail || t('complete.undo.error'))) },
    });
    load();
  }

  function folded(label, items, { onOpen } = {}) {
    const body = h('ul', { class: 'crows' }, items);
    const d = h('details', { class: 'cfold' }, h('summary', { class: 'cfold__sum' }, icon('chevron', 'cfold__chev'), h('span', { text: label })), body);
    if (onOpen) d.addEventListener('toggle', () => { if (d.open) onOpen(body); }, { once: true });
    return d;
  }

  function disconnect() {
    for (const ro of observers) ro.disconnect();
    observers.clear();
  }

  function paint() {
    paintChips();
    disconnect();
    const groups = data.groups;
    renders = [];
    requestPaints = [];
    fill(list, groups.map(card));
    for (const r of renders) r();
    for (const r of requestPaints) r();
    if (!groups.length) {
      const any = data.completed.length || data.hidden_count;
      fill(status, h('div', { class: 'state' },
        h('p', { class: 'state__title', text: any ? t('complete.empty.done') : t('complete.empty.none') }),
        h('p', { class: 'state__text', text: any
          ? t('complete.empty.doneText')
          : t('complete.empty.noneText') })));
    } else fill(status);
    const parts = [];
    if (data.completed.length) parts.push(folded(t('complete.completed', { n: data.completed.length }), data.completed.map((g) => row(g))));
    if (data.hidden_count) {
      parts.push(folded(t('complete.showHidden', { n: data.hidden_count }), [], {
        onOpen: async (body) => {
          try {
            const r = await api.completions({ kind, hidden: true });
            fill(body, r.hidden.map((g) => row(g, {
              action: h('button', { type: 'button', class: 'linkbtn', onclick: () => api.unhideCompletion(g.key).then(load).catch((e) => toast(e.detail || t('complete.unhide.error'))) }, t('complete.unhide')),
            })));
          } catch (err) { fill(body, errorBox(err)); }
        },
      }));
    }
    fill(folds, parts);
  }

  // The target group's card (or its row among the completed ones, folded open), scrolled to with a short glow.
  function reveal(key) {
    const el = [...root.querySelectorAll('[data-key]')].find((x) => x.dataset.key === key);
    if (!el) return;
    const fold = el.closest('details');
    if (fold) fold.open = true;
    el.classList.add('is-target');
    // Jump (a smooth scroll over a long list drifts as cards above settle), then correct once if layout moved.
    const place = () => el.scrollIntoView({ block: 'start', behavior: 'auto' });
    requestAnimationFrame(() => {
      place();
      setTimeout(() => { if (alive && Math.abs(el.getBoundingClientRect().top - parseFloat(getComputedStyle(el).scrollMarginTop || '0')) > 4) place(); }, 300);
    });
  }

  const cardOf = (key) => [...list.children].find((x) => x.dataset.key === key);

  // Before a refresh after a mark: where the group being worked on sits on screen. When it is not shown (finished,
  // or hidden) the last known offset is kept, so an Undo that brings it back puts it where it was.
  function takeAnchor() {
    if (!anchorKey) return null;
    const el = cardOf(anchorKey);
    const prev = anchor?.key === anchorKey ? anchor.top : null;
    return { key: anchorKey, top: el ? el.getBoundingClientRect().top : prev, y: window.scrollY, at: el ? [...list.children].indexOf(el) : -1 };
  }

  // After it: the group back at the same offset even if it moved in the list (with the short glow when it did);
  // gone, the page stays where it was instead of jumping.
  function keepInView(a) {
    const el = cardOf(a.key);
    if (!el || a.top == null) { window.scrollTo(0, a.y); return; }
    const place = () => window.scrollBy(0, el.getBoundingClientRect().top - a.top);
    place();
    requestAnimationFrame(() => { if (alive && el.isConnected) place(); }); // once more, after any late layout
    if ([...list.children].indexOf(el) !== a.at) el.classList.add('is-target');
  }

  async function load() {
    const seq = ++token;
    const want = target;
    if (want && kind && kind !== kindOfKey(want)) { kind = null; paintChips(); } // for this visit only (not stored)
    if (!data) fill(list, Array.from({ length: 3 }, () => h('li', { class: 'cgroup cgroup--skeleton', 'aria-hidden': 'true' },
      h('div', { class: 'skel skel--line skel--short' }), h('div', { class: 'skel skel--line' }),
      h('ul', { class: 'cgrid cgrid--skeleton' }, Array.from({ length: 8 }, () => h('li', { class: 'cfilm' }, h('div', { class: 'poster skel' })))))));
    try {
      const r = await api.completions({ kind });
      if (!alive || seq !== token) return;
      if (kind && !kindCount(r.counts, kind)) { // a remembered kind with no groups left: back to All
        kind = null;
        storeKind(null);
        return load();
      }
      data = r;
      if (want && data.groups.find((g) => g.key === want)?.ordered) expanded.add(want); // a saga in full
      paint();
      if (want) { target = null; anchorPending = false; reveal(want); } else if (anchorPending) { anchorPending = false; keepInView(anchor); }
    } catch (err) {
      if (alive && seq === token) { fill(list); fill(status, errorBox(err, load)); }
    }
  }

  // A film marked, voted or unmarked in the panel (`movienight:marked`, fired once the server accepted it) changes the counts: refresh quietly.
  // The group the film was opened from stays in view while the list re-sorts (also after an Undo).
  const onSeen = () => {
    if (data) { anchor = takeAnchor(); anchorPending = Boolean(anchor); }
    load();
  };
  window.addEventListener('movienight:marked', onSeen);
  paintChips();
  load();

  // The "Part of" line asks for its group even when it is the one already shown (scrolled away from since).
  const onGroup = (e) => { shownTarget = target = e.detail; load(); };
  window.addEventListener(GROUP_EVENT, onGroup);

  return {
    update(route) {
      if (!route.group || route.group === shownTarget) return;
      shownTarget = target = route.group;
      load();
    },
    destroy() { alive = false; disconnect(); window.removeEventListener('movienight:marked', onSeen); window.removeEventListener(GROUP_EVENT, onGroup); },
  };
}
