// <imports> generated from what this file uses; edit the code, not this list
import { copyText, showText, ticked, toast } from '/js/dialogs.js';
import { el } from '/js/dom.js';
import { icon } from '/js/icons.js';
import { delJSON, getJSON, patchJSON, postJSON, setTitle } from '/js/reconnect.js';
import { view } from '/js/state.js';
import { openUrl } from '/js/termpaths.js';
import { t } from '/js/words.js';
// </imports>
/* ------------------------------------------------------------------ bookmarks */

/** Web addresses kept for good, each with a line saying what it is (app/bookmarks.py).
 *
 *  The link tray is a desk's scratch list and forgets; this is the list you meant to keep — the
 *  dashboard of a run, a paper, the page of a service — on every desk and every device. An agent
 *  adds to it as often as a hand does ("put it in the bookmarks with a short description"), so the
 *  screen follows the server: a change made anywhere redraws it (`bookmarksChanged`, from the bell
 *  stream). A star in the link tray keeps a URL here too.
 */
let marks = null;                       // the list as last read, or null before the first read
const markWatchers = new Set();

export async function loadBookmarks() {
  try { marks = (await getJSON('/api/bookmarks')).items || []; } catch { marks ||= []; }
  for (const draw of markWatchers) draw();
  return marks;
}

/** The server said the list changed (here, on another device, or by an agent). */
export function bookmarksChanged() {
  if (marks !== null || markWatchers.size) loadBookmarks();
}

/** Call `draw` whenever the list changes, reading it first if nobody has yet. Returns the undo. */
export function watchBookmarks(draw) {
  markWatchers.add(draw);
  if (marks === null) loadBookmarks();
  return () => markWatchers.delete(draw);
}

export const isBookmarked = (url) => (marks || []).some((b) => b.url === url);

/** Kept (a star in the tray, a link's menu): asks nothing, says where it went. */
export async function keepBookmark(url, title = '') {
  try {
    const said = await postJSON('/api/bookmarks', { url, title });
    await loadBookmarks();
    toast(said.already ? t('Already in your bookmarks (#{n})', { n: said.n }) : t('Kept in Bookmarks as #{n}', { n: said.n }));
    return said;
  } catch (e) { toast(e.message, true); return null; }
}

export async function forgetBookmark(one) {
  await delJSON(`/api/bookmarks/${one.id}`);
  await loadBookmarks();
}

/** Where an address goes, said briefly: the host without `www.`, then the path. */
function bookmarkWhere(url) {
  try {
    const u = new URL(url);
    const path = (u.pathname === '/' ? '' : u.pathname) + u.search;
    return { host: u.host.replace(/^www\./, ''), path };
  } catch { return { host: url, path: '' }; }
}

const keptOn = (at) => new Date(at * 1000).toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' });

export async function screenBookmarks() {
  setTitle(t('Bookmarks'));
  const wrap = el('div', { className: 'settings bookmarks' });
  view.replaceChildren(wrap);
  let markNeedle = '';
  let editing = null;                    // the id of the one being changed

  /* The form: the address first (what a paste fills), its name and what it is beside it. */
  const urlBox = el('input', { type: 'url', className: 'todobox bmurl', placeholder: t('https://… the address'),
    spellcheck: false, autocomplete: 'off', 'aria-label': t('Address') });
  const titleBox = el('input', { type: 'text', className: 'todobox bmtitle', placeholder: t('a short name (optional)'),
    'aria-label': t('Name') });
  const noteBox = el('input', { type: 'text', className: 'todobox bmnote', placeholder: t('what it is (optional)'),
    'aria-label': t('Description') });
  const add = async () => {
    const url = urlBox.value.trim();
    if (!url) { urlBox.focus(); return; }
    try {
      const said = await postJSON('/api/bookmarks', { url, title: titleBox.value, note: noteBox.value });
      if (said.already) toast(t('Already in your bookmarks (#{n}): its words are brought up to date', { n: said.n }));
      urlBox.value = titleBox.value = noteBox.value = '';
      await loadBookmarks();
    } catch (e) { toast(e.message, true); }
  };
  for (const box of [urlBox, titleBox, noteBox]) {
    box.onkeydown = (e) => { if (e.key === 'Enter') { e.preventDefault(); add(); } };
  }

  const find = el('input', {
    type: 'search', className: 'jfind', placeholder: t('filter'), spellcheck: false,
    'aria-label': t('Filter bookmarks'),
    oninput: (e) => { markNeedle = e.target.value.trim().toLowerCase(); paint(); },
  });
  const count = el('span', { className: 'bmcount' });
  const rows = el('div', { className: 'bmlist' });
  const hint = el('p', { className: 'hint bmhint', textContent:
    t('An agent can keep one for you too: “put this page in my bookmarks with a short description”.') });

  const editRow = (one) => {
    const u = el('input', { type: 'url', className: 'todobox', value: one.url, 'aria-label': t('Address') });
    const n = el('input', { type: 'text', className: 'todobox', value: one.title, placeholder: t('a short name (optional)'), 'aria-label': t('Name') });
    const d = el('textarea', { className: 'todobox bmnotebox', rows: 2, value: one.note, placeholder: t('what it is (optional)'), 'aria-label': t('Description') });
    const save = async () => {
      try {
        await patchJSON(`/api/bookmarks/${one.id}`, { url: u.value, title: n.value, note: d.value });
        editing = null;
        await loadBookmarks();
      } catch (e) { toast(e.message, true); }
    };
    const cancel = () => { editing = null; paint(); };
    for (const box of [u, n, d]) {
      box.onkeydown = (e) => {
        if (e.key === 'Escape') { e.preventDefault(); cancel(); }
        if (e.key === 'Enter' && (box !== d || e.ctrlKey || e.metaKey)) { e.preventDefault(); save(); }
      };
    }
    setTimeout(() => n.focus(), 0);
    return el('div', { className: 'bmrow editing' }, [
      el('div', { className: 'bmedit' }, [u, n, d,
        el('div', { className: 'bmeditbar' }, [
          el('button', { type: 'button', className: 'primary inline', textContent: t('Save'), onclick: save }),
          el('button', { type: 'button', className: 'inline', textContent: t('Cancel'), onclick: cancel }),
        ])]),
    ]);
  };

  const row = (one) => {
    const where = bookmarkWhere(one.url);
    const open = el('a', { className: 'bmopen', href: one.url, target: '_blank', rel: 'noopener noreferrer', title: one.url }, [
      el('span', { className: 'bmname', textContent: one.title || where.host + where.path }),
      el('span', { className: 'bmurlline' }, [
        el('span', { className: 'bmhost', textContent: where.host }),
        el('span', { className: 'bmpath', textContent: where.path }),
      ]),
    ]);
    // Through openUrl, not the browser's own: a localhost address is this machine's, served here.
    open.onclick = (e) => {
      if (e.ctrlKey || e.metaKey || e.shiftKey || e.button) return;
      e.preventDefault();
      openUrl(one.url);
    };
    const copy = el('button', { type: 'button', className: 'winbtn', title: t('Copy the address'), 'aria-label': t('Copy the address') }, icon('copy'));
    copy.onclick = async () => { if (await copyText(one.url)) ticked(copy, 'copy'); else showText(t('Address'), one.url); };
    const edit = el('button', { type: 'button', className: 'winbtn', title: t('Change it'), 'aria-label': t('Change it') }, icon('rename'));
    edit.onclick = () => { editing = one.id; paint(); };
    const drop = el('button', { type: 'button', className: 'winbtn', title: t('Forget it'), 'aria-label': t('Forget it') }, icon('trash'));
    drop.onclick = async () => {
      try {
        await forgetBookmark(one);
        toast(t('Forgot bookmark #{n}', { n: one.n }));
      } catch (e) { toast(e.message, true); }
    };
    return el('div', { className: 'bmrow' }, [
      el('span', { className: 'bmnum', textContent: `#${one.n}`, title: t('Say this number to an agent: “open bookmark {n}”', { n: one.n }) }),
      el('div', { className: 'bmbody' }, [
        open,
        one.note ? el('p', { className: 'bmdesc', textContent: one.note }) : null,
        el('span', { className: 'bmmeta' }, [
          keptOn(one.at),
          one.by ? el('span', { className: 'bmby', textContent: ` · ${t('kept by {who}', { who: one.by })}` }) : null,
        ]),
      ]),
      el('div', { className: 'bmacts' }, [copy, edit, drop]),
    ]);
  };

  function paint() {
    if (!wrap.isConnected) { markWatchers.delete(paint); return; }
    const items = marks || [];
    const want = items.filter((one) => !markNeedle
      || `${one.url} ${one.title} ${one.note} ${one.by}`.toLowerCase().includes(markNeedle));
    count.textContent = markNeedle ? t('{n} of {total}', { n: want.length, total: items.length }) : String(items.length);
    rows.replaceChildren();
    if (!items.length) {
      rows.append(el('p', { className: 'empty', textContent: t('No bookmarks yet.') }));
    } else if (!want.length) {
      rows.append(el('p', { className: 'empty', textContent: t('Nothing matches that.') }));
    }
    for (const one of want) rows.append(one.id === editing ? editRow(one) : row(one));
  }

  wrap.append(
    el('div', { className: 'bmadd' }, [urlBox, titleBox, noteBox,
      el('button', { type: 'button', className: 'primary inline', textContent: t('Keep'), onclick: add })]),
    el('div', { className: 'jbar bmbar' }, [find, count]),
    rows,
    hint,
  );
  markWatchers.add(paint);
  paint();
  await loadBookmarks();
}
