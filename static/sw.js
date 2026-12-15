// App shell only. The API and the terminal must never be served from a cache — stale
// file listings are confusing, and a cached WebSocket is meaningless.
const CACHE = 'argus-v385';
const SHELL = [
  '/',
  '/style.css',
  '/app.js',
  '/js/state.js',
  '/js/dom.js',
  '/js/signin.js',
  '/js/core.js',
  '/js/theme.js',
  '/js/plumbing.js',
  '/js/words.js',
  '/js/reconnect.js',
  '/js/dialogs.js',
  '/js/dictate.js',
  '/js/icons.js',
  '/js/fileicons.js',
  '/js/filerows.js',
  '/js/pointing.js',
  '/js/router.js',
  '/js/screens.js',
  '/js/viewers.js',
  '/js/vitals.js',
  '/js/since.js',
  '/js/sidebar.js',
  '/js/railfilter.js',
  '/js/terminal.js',
  '/js/termpaths.js',
  '/js/typedline.js',
  '/js/team.js',
  '/js/teamgraph.js',
  '/js/teameditor.js',
  '/js/teamcanvas.js',
  '/js/imefix.js',
  '/js/packs.js',
  '/js/changes.js',
  '/js/patchfilter.js',
  '/js/textmatch.js',
  '/js/linkparts.js',
  '/js/iconname.js',
  '/js/themepicker.js',
  '/js/mountwizard.js',
  '/js/syncsheet.js',
  '/js/tmuxwheel.js',
  '/js/wall.js',
  '/js/shortcuts.js',
  '/js/bells.js',
  '/js/handover.js',
  '/js/chains.js',
  '/js/tray.js',
  '/js/notes.js',
  '/js/bookmarks.js',
  '/js/needs.js',
  '/js/agentcan.js',
  '/js/argusmap.js',
  '/js/palette.js',
  '/js/langpick.js',
  '/js/whatsnew.js',
  '/js/computers.js',
  '/js/backup.js',
  '/js/turnchat.js',
  '/js/keyboard.js',
  '/js/linejoin.js',
  '/js/todowhen.js',
  '/js/installing.js',
  '/js/inapp.js',
  '/js/askcards.js',
  '/js/picking.js',
  '/js/counts.js',
  '/js/markup.js',
  '/js/main.js',
  '/manifest.webmanifest',
  '/vendor/xterm-6.0.0/xterm.mjs',
  '/vendor/xterm-6.0.0/addon-fit.mjs',
  '/vendor/xterm-6.0.0/addon-webgl.mjs',
  '/vendor/xterm-6.0.0/xterm.css',
];

// Deliberately no skipWaiting() here: a new worker stays in `waiting` until the page
// asks for it, which is what lets the app say "there is an update" instead of swapping
// itself out from under an open terminal.
self.addEventListener('install', (e) => {
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)));
});

self.addEventListener('message', (e) => {
  if (e.data?.type === 'SKIP_WAITING') self.skipWaiting();
});

self.addEventListener('activate', (e) => {
  e.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim()),
  );
});

self.addEventListener('fetch', (e) => {
  const url = new URL(e.request.url);
  if (url.pathname.startsWith('/api') || url.pathname.startsWith('/ws')) return;
  /* And never anything under /proxy.
   *
   *  That is somebody else's application, reached through this one. Keeping it in this cache
   *  is wrong three ways: it is not the app shell, it can be any size at all, and a stale copy
   *  served offline would be indistinguishable from the live thing. Worse, the fallback below
   *  used to hand *Argus's own page* to a failed request inside a proxied window — so a second
   *  copy of the app booted inside the frame, with no token, and asked to reload. In a loop.
   */
  if (url.pathname.startsWith('/proxy/')) return;
  if (e.request.method !== 'GET') return;

  // Network first, so a rebuilt frontend reaches an installed PWA; the cache is the
  // fallback for a phone that has wandered off the network.
  e.respondWith(
    fetch(e.request)
      .then((res) => {
        const copy = res.clone();
        caches.open(CACHE).then((c) => c.put(e.request, copy)).catch(() => {});
        return res;
      })
      /* The shell only for a *navigation*.
       *
       *  A stylesheet or a script that failed is not improved by being handed a page: the
       *  browser gets HTML where it asked for JavaScript, refuses to run it, and what you see
       *  is a page with no behaviour and no explanation. Failing properly is better — the
       *  console then says which file did not load.
       */
      // ignoreSearch: the page asks for `/js/x.js?v=<hash>` (versioned by the server), the
      // shell was cached as `/js/x.js` — offline, either answers.
      .catch(() => caches.match(e.request, { ignoreSearch: true }).then((hit) => hit
        || (e.request.mode === 'navigate' ? caches.match('/') : Response.error()))),
  );
});
