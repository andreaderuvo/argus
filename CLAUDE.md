# CLAUDE.md — argus

Python + FastAPI backend serving a mobile-first vanilla-JS PWA to browse files and attach
to tmux sessions from a phone, with a **real PTY** (not capture-pane polling). No build
step, no bundler: the frontend is plain ES modules and xterm.js is vendored.

## ⚠️ Never touch the default tmux socket

This machine's tmux server holds long-running work (AI agents, benchmarks). A tmux server
that dies takes **every session on its socket** with it — that already happened once, on
2026-07-27, and cost 9 sessions.

Therefore, for anything in this repo:

```bash
# running the server in dev — always pin a throwaway socket
python3 -m app.main --config /tmp/argus-test.yaml --socket argus-test --listen 127.0.0.1:8399

# any tmux command you type while testing — always -L
tmux -L argus-test new-session -d -s probe -x 90 -y 25
tmux -L argus-test kill-server          # safe: only the test server
```

A bare `tmux …`, or the app with no `tmux_socket`/`--socket`, drives the real server. The
socket is printed in the startup banner (`tmux    socket …`) — check it before testing.

Also: `pgrep -f`/`pkill -f` with a pattern that appears in your own command line kills the
shell running it. Write `pgrep -f 'app[.]main'`, never `pgrep -f 'app.main'`.

## ⚠️ `tmux capture-pane -p` crashes tmux on some builds

`tmux-3.3a-13.20230918gitb202a2f.el10` has heap corruption in `cmd_capture_pane_exec`:

```
free() → malloc_printerr → abort      #7 cmd_capture_pane_exec
```

Reproducible on the **first** `capture-pane -p` against a freshly created server, no
attach needed. It aborts the whole server, killing every session on that socket. Seen four times on the machine this was written on, twice during benchmarks.

Do not run `capture-pane -p` on a machine with that build, even on a test socket, unless
you mean to lose that server. The app never calls it — verify that stays true (`grep -rn capture
app/`). This is also why the product does a real PTY instead of capture-pane polling.

## Run & test

```bash
python3 -m pytest -q -n 16                 # everything, browser suite included: ~1m50 (12 min on one worker)
python3 -m pytest -q -n 16 -m "not browser"   # the quick loop, Python only
npm test                                   # the same as the first line
npm ci                                     # once, for ESLint (development only)
python3 -m app.main --help
python3 -m app.main --listen 0.0.0.0:8090  # config auto-created on first run
python3 -m app.main --print-url            # the URL including the token
```

`-n` is pytest-xdist: every worker starts its own Argus (its own port, temp HOME and tmux socket
`argus-t-<pid>-<n>`) and its own Chromium, so they do not share anything; measured 858 green twice
at 16 workers. A test that reads its own process name sees "[pytest-xdist runner]".

Dependencies are already in the conda base env (fastapi, uvicorn, pyyaml, pytest, pytest-xdist, httpx);
`requirements.txt` lists them for anywhere else.

**The browser harness** (`tests/browser/`) is how the frontend is tested, since it has no
build step to catch anything. A real Argus is started as a subprocess with a temp config, a
temp root full of sample files, its own `HOME` and a tmux socket `argus-t-<pid>-<n>` — never the
default one — and a headless Chromium drives it over CDP (`cdp.py`, on `websockets`). Things
worth knowing before adding a test:

- **Any problem fails the test by itself**: an uncaught exception, a console error, a 4xx/5xx or
  failed request of ours, a `.js` answered with HTML (a missing module — `serve_static` falls
  back to the index). There is no expected 404: the wall asks for `PLAN/BRIDGE.argus.md` with `missing_ok` and gets 204.
- Every test gets a fresh browser **context** (own localStorage) and the server's `/api/prefs`
  is emptied around it — preferences live on the server too, and would leak between tests.
- Desktop means a **mouse**: headless Chromium reports no hover and no fine pointer, so it is
  started with `--blink-settings` declaring one. Never call `setTouchEmulationEnabled(false)` —
  it resets to "no pointer", not to the mouse. Phone pages get touch emulation and real taps.
- Taps are converted from layout to screen pixels, in case a page is wider than the phone and
  the phone shrinks it (the header was 424px until 2026-10-02; `test_layout.py` keeps it ≤ 360).
- The terminal is checked by **effect** (a typed command writes a file): xterm draws on a
  canvas, and reading the pane back is never an option here (see the crash above).
- `tests/test_modules.py` checks the module graph without a browser: every import resolves,
  every module is reachable from `app.js` and listed in `sw.js`'s SHELL, nothing imports
  `app.js` back, and ESLint (`eslint.config.js`: `no-undef`, `no-import-assign`, correctness
  only) is clean. `tests/frontend_source.py` is how a test reads the JS as text — all of it,
  however many modules it is split into.
- Chromium: `$ARGUS_CHROMIUM`, else Playwright's cache, else the PATH; missing → skip, unless
  `ARGUS_BROWSER_REQUIRED=1` (CI), which makes it a failure.
- The suite was checked against itself: seven deliberate bugs (a misspelt name in a rare path,
  a screen that throws, a console error, kill without confirmation, a broken figure URL, the
  versions wiped on pick) — every one fails it.

## Layout

```
app/main.py       CLI (argparse), app assembly, static handler, banner
app/config.py     YAML config + first-run token generation; `tmux_socket`, `allow_write`
app/auth.py       Bearer header + ?token=, raw ASGI so it also gates WebSockets
app/safepath.py   path jail — canonicalize, then prefix-check the roots. The critical module.
app/files.py      list / read / download / search, document text, tail of big files
app/fsops.py      mkdir / rename / move / copy / delete — refused unless allow_write
app/tmux.py       Socket (-L/-S) + list-sessions parsing
app/term.py       PTY ↔ WebSocket bridge
static/           index.html, app.js, style.css, sw.js, vendor/{xterm-6.0.0,marked-18.0.7}
static/js/        the frontend, one module per section of what used to be app.js
scripts/modules.mjs  regenerates the import blocks; moves code between modules safely
```

The frontend is plain ES modules, no bundler and no build step. Editing `static/` and
reloading is the whole loop — only Python changes need the server restarted.

**The modules** (`static/js/`, split from a 16,600-line app.js on 2026-09-28, behaviour
unchanged and the browser suite green at every step):

```
app.js         the entry point: one import. Kept by name (index.html, sw.js, PWAs know it)
js/main.js     the boot. Imported by app.js alone; its body runs after every section
js/state.js    storage keys, the tmuxc.* migration, DOM handles, DEFAULTS, prefs, token,
               server, live and the other shared lets + their setters. Imports NOTHING.
js/dom.js      el(), svg() — the builders. Imports nothing.
js/words.js    t(), the language catalogue.        js/icons.js   the icon set
js/core.js     prefs sync, the header's wiring     js/reconnect.js  api(), getJSON…, the veil
js/router.js   render(), go()                      js/screens.js the ordinary screens
js/filerows.js file rows and the browser           js/viewers.js PDF, images, markdown, …
js/sidebar.js  sidebar, drawer, rail               js/wall.js    desks and windows (3,000 lines)
js/termpaths.js clickable paths in a terminal      js/tray.js    the link tray
js/handover.js prompts, placeholders, pairs        js/since.js   while you were away
js/vitals.js · bells.js · shortcuts.js · counts.js · markup.js · theme.js · plumbing.js ·
js/pointing.js · fileicons.js · dialogs.js · terminal.js · chains.js · installing.js
```

Rules the tests enforce (`tests/test_modules.py`), each learnt the hard way during the split:

- **Imports are generated.** Each file has one `// <imports>` block; never edit it — write the
  code, then `npm run relink`. A stale block fails the tests. ESLint's `no-undef` says a name
  is missing, `no-import-assign` that an imported `let` is being assigned: give it a setter in
  its own module (`node scripts/modules.mjs setters /js/state.js name`), because an ES import
  is read-only.
- **Load order is not file order.** The sections import each other in circles, so a module's
  top-level code may run before a module it reads from. Reading another module's `const`/`let`
  *at load* — directly or through a function called at load — is only allowed from a module in
  no import cycle (state.js, dom.js, words.js, icons.js…). `tests/js/loadorder.mjs` follows the
  calls and names the chain. It found `buildDrawer → icon → svg` reading `SVG_NS` before
  words.js had run, which is why dom.js exists. Functions are hoisted; helpers written as
  `const f = () => …` are not (`node scripts/modules.mjs hoist`).
- **A module run for its effect needs an import for it** (`import '/js/plumbing.js'` in
  main.js): nothing uses its exports, and without that line the token in the banner link would
  never be read. Unreachable modules fail the tests.
- Every module is in `sw.js`'s SHELL (tested); bump `CACHE` when the set changes.

## Frontend notes

- **Editing the tmux config** lives at `#/tmuxconf` (Settings → tmux configuration): the
  ordinary editor on `tmux.conf_path()`, plus "apply to every session". Applying is one
  `source-file` — tmux options belong to the *server*, so there is nothing to do per
  session — but sourcing **runs** the file, and a bad line can end the server holding all
  the work. So `check_conf()` tries it first on a throwaway socket (`argus-conf-check`):
  a bare server with `-f /dev/null`, then the same `source-file`. Starting that test
  server with `-f <path>` instead does *not* work — tmux shows those errors in the
  client's window, so a broken file came back looking fine. And the complaint arrives on
  **stdout**, not stderr; reading the wrong stream loses the line number.

- **A phone keyboard commits a word twice.** Android's predictive input delivers the
  commit as its own input event on top of what the composition already produced, so tmux
  received the word, then the word again. `attachTerminal` records the text of each
  `compositionend` and drops a *second* identical chunk within 250ms of it — the first one
  always goes through, because a keyboard that does not duplicate would otherwise lose the
  word entirely. Reproducible with CDP: `Input.imeSetComposition` then two
  `Input.insertText` gives `["listeria","listeria"]` without the guard and `["listeria"]`
  with it, while ordinary keystrokes stay `["l","s"]`.
- **A phone keyboard's edits are sent as edits** (`static/js/imefix.js`, tests/browser/
  test_phone_keyboard.py). xterm.js 6.0.0 + Chrome on Android (xtermjs#3600): keys arrive as 229
  and xterm diffs its hidden textarea with `after.replace(before, '')` — so e→è resent the WHOLE
  textarea, an autocorrection the whole line, a keyboard-made deletion was lost, a word composed
  again was sent on top ("an accent and the terminal copies words at random", 2026-10-10).
  `fixPhoneKeyboards(term)` replaces `_handleAnyTextareaChanges`, wraps `compositionstart` /
  `_finalizeComposition(true)` and listens for delete input events: each becomes DEL per removed
  code point + the inserted text, once. Reached by name and checked first: a later xterm without
  those internals keeps its own behaviour. Tests replay Android's event sequences into a pane
  whose program records the raw bytes.
- **The wheel moves tmux's history by distance** (`static/js/tmuxwheel.js`, tests/browser/
  test_tmux_wheel.py). With tmux's `mouse on`, xterm.js 6 sends ONE wheel report per event (tmux
  scrolls 5 lines for each) whatever the distance — a flick was worth a nudge — and the phone's
  drag, which asks for several turns in one synthetic event, got one ("scrolling feels slow",
  2026-10-10). `attachCustomWheelEventHandler`: pixels carried and turned into reports, one per
  `perWheel` (measured, else 5) lines of movement × the Settings speed; synthetic LINE events get
  exactly `deltaY` reports; up from the live end one more (it only enters copy mode) unless a
  full-screen program has the pane. xterm calls the handler twice per event (two listeners):
  a WeakSet answers once. Reports go through `coreMouseService.triggerMouseEvent` (checked).
- **"Back to the live end" talks to tmux, not to xterm.** Scrolling here never scrolls the
  browser: tmux owns the scrollback, so a wheel over the pane puts *tmux* into copy-mode
  and `term.buffer` never moves — which is why a first attempt built on `viewportY` and
  `scrollToBottom()` did nothing at all. The button posts `send-keys -X cancel`, which ends
  copy-mode and, outside it, answers "not in a mode" without typing a `q` into the shell.
  It follows tmux rather than the wheel: `#{pane_in_mode}` is polled every 2.5s while the
  terminal is on screen (and not at all when it is parked or the tab is hidden), so it
  appears however you entered history — the prefix `^B [` is the only way in when a program
  has taken the mouse — and leaves however you left. A wheel-up just triggers an immediate
  check, in the **capture** phase, because xterm consumes the wheel and stops it bubbling.
  With tmux attached the terminal has no scrollback of its own: measured, always 0/0, which
  is why nothing here can be built on `viewportY`.
- **Double-click maximises and un-maximises**, and the size it had before is stored *with*
  the geometry (`prev`), not in `dataset` alone — the DOM is thrown away by a reload or a
  tab switch, which is how un-maximising used to land on a default. Two things had to be
  true for it to work at all: a press that never travels is a click, not a drag, or
  `dragBy`'s settle handler rewrites the geometry and clears the maximised state before the
  `dblclick` even arrives; and moving or resizing by hand forgets the remembered size,
  because that is now where you want the window.
- **A window's actions live in its title bar, and so its ⋮** (2026-10-31, tests/browser/
  test_window_actions.py). Nothing under the title is a row of actions: a file browser's (star, new
  folder, upload, fetch, text, sync) go in through `fileBrowser({actionsInto})`, a document's (select,
  copy, a browser here, link, path, star) through `putStrip(host, path, buttonsInto)`; both into a
  `.winacts` span (display: contents) of `.winextras`, redrawn as the folder or file changes. What
  changes what you see stays in the content: a folder's path and view, a PDF's pages, filters. The ⋮
  draws a rule between the content's actions and the window's own. `page.window_action(win, label)`
  in tests/browser/cdp.py reaches one the way a person does.
- **No button in a title bar is a drag handle.** `dragBy` used to skip an explicit list of
  the four buttons that existed when it was written; every button added since — the
  viewer's download, edit, source and watch, the terminal's copy and size — began a drag
  instead. `setPointerCapture` then retargets the release, so the events read
  `pointerdown -> Download`, `pointerup -> DIV`, `click -> DIV`: the button is pressed and
  the click is delivered to the bar. It now skips anything inside a `button`.
- **URLs in a session are clickable too**, not only paths: xterm ships no web-link
  provider and ours skipped anything with `://`. The interesting case is a loopback URL —
  an agent saying "serving on http://localhost:5002" — because on the phone reading it,
  localhost is the phone. Argus is already on the right machine, so it opens the port and
  serves it through `/proxy/<port>/` instead. That decision reads `allow_proxy`, which
  `/api/config` did not expose; the ports screen got it from `/api/ports`, so a clicked
  link saw "off" and refused.
- **Markdown figures** are resolved against the document's folder and fetched through
  `/api/file` — the jail still decides what can be read. They used to be deleted outright
  (anything not `http(s):`), which quietly threw away the plots that are the point of a
  report.
- **A browser window lands where the desk says** (`ws.home`), or in the home directory,
  rather than in the folder it was last left in — except at the moment of creation, when
  clicking a folder has to land on that folder (`spec.fresh`). Browser windows therefore
  carry an `id`: identity used to be the path, so two of them in one desk on the same
  folder collided and navigating changed the window's identity and its geometry key.
- **The PDF finder folds into a button** over the page. A search row costs a strip of every
  document for as long as it is open, and nobody is searching most of the time. Note
  `.pdfwrap` needs `height: 100%` *and* `flex: 1`: the preview screen's host is not a flex
  container, and `flex` alone collapsed the viewer to 150px.
- **PDF search** is `pdftotext -q -- file -` split on form feeds, so one pass gives every
  page in order and "which page is this on" becomes answerable. `NoExtractor` and
  `Unreadable` are separate: telling someone the server cannot search PDFs when the truth
  is that *this* PDF is damaged sends them looking in the wrong place. A PDF with no text
  at all says it is probably a scan.
- **A paste has to be legible.** The upload of a screenshot is over in a blink, so
  without help nothing on screen changes long enough to be seen. Three stages, one each:
  the destination pane lights for 700ms, the progress bar stays up for `BAR_MINIMUM`
  (1.4s) and ends reading "saved screenshot-3.png", and the new row is revealed and
  flashed — the same gesture a path clicked in a terminal gets. Deliberately *one* channel
  at the bottom of the screen: a toast and the bar share that corner and covered each
  other.
- **Pasting an image** goes through the ordinary upload with a `sequence` field: the
  server picks the first free `screenshot-N.ext`, because the clipboard offers the same
  "image.png" every time and the folder is the only thing that knows what is taken. The
  paste handler ignores events from inputs, textareas and terminals — those own their own
  paste — and targets the last pane touched.
- **`drawTree` builds into a fragment and swaps it in.** It used to empty the container
  and *then* await: two draws racing (a reload plus `refreshAllBrowsers`) each cleared and
  each appended, and the folder listed everything twice. `paint()` also carries a
  generation counter so a slow answer cannot land on top of a newer one.
- **A listing notices files it did not create.** `/api/files` is fetched once per folder,
  and the app only refreshed after *its own* operations — a file written by a job in tmux
  never passed through it, so the folder just sat there. A 5s watcher re-asks and redraws
  only when the signature (`name:size:mtime` per entry) differs, so the scroll position
  survives; it stops itself when the pane leaves the DOM, since nothing calls a teardown.
  Flat listings only: re-running a tree would close every branch you opened, so the tree
  has the refresh button instead.

- **Each desk can have its own folder** (`ws.home`): the Browser button and a session
  started from the desk both begin there instead of the global home. Set from the tab
  menu, which offers the roots *and* the folders the desk's browsers already show —
  usually the one meant.
- **The window list** (`windowSheet`) exists because a free-floating window can end up
  completely behind another one, and then nothing on screen says it is there. A window is
  called `hidden` only when something in front of it covers it corner to corner —
  overlapping a little is the normal state of a desk — and `off the desk` when it has
  drifted past the edge. Raising one also drags it back inside, and flashes it, because
  raising a window that was already on top would otherwise answer with nothing.

- **A selection is offered to the desk's other sessions** (`showSelectionOffer` in wall.js,
  `handle.onSelected` in termpaths.js, `tests/browser/test_seloffer.py`). Select text in one
  terminal and a button appears where the mouse let go; it types the text into another
  session of the desk, not sent. Two sources: xterm's own selection, read on the release, and
  tmux's — with `mouse on` + `set-clipboard on` the browser never sees a selection, the copy
  arrives as OSC 52 just after the release. Either counts only within 2 s of a release *in that
  window* (tmux sends the copy to every client). **Claude Code and Codex keep the mouse**
  (tmux `mouse_any_flag`=1, alternate screen): a drag over them goes to them and selects nothing,
  which is why it worked with every fake agent and never on a real one. Shift-drag selects in
  xterm regardless; a plain drag over such a program that ends with nothing selected says so
  once a visit (`onUncaughtDrag`). Test fakes that stand in for an agent should turn on mouse
  reporting too (`KEEPS_MOUSE` in test_seloffer.py). In CDP a drag needs `buttons: 1` on each move,
  and a fitted terminal has many more rows than the session was created with.
- **Search, beside Send to…** (`searchTheWeb`, `SEARCH_ENGINES` in wall.js, test_seloffer.py): the
  selection looked up in a new tab — so a desk with one terminal now gets the offer too, with
  Search alone. `prefs.searchEngine` (Settings → Sessions); a page has no way to learn the
  browser's default engine (only extensions do), hence the choice. The test replaces
  `window.open` so nothing leaves for the web.
- **"Also →": a prompt typed to one agent, given to another of the desk** (wall.js
  `paintAlso`/`submittedAlso`, termpaths.js `typed`, `tests/browser/test_also.py`). A press
  **sends it now** (typed, with its Enter). It first armed and waited for the Enter in the
  source window; a server-side trace of a real use (since removed) showed armed, disarmed, armed
  again and no Enter — the button looked dead. When something only fails in the user's real
  setup, a short-lived trace to the server finds it faster than more guesses. The line is
  rebuilt from the keystrokes, never read off the screen (`static/js/typedline.js`, a leaf module
  tested in Node by `tests/test_typedline.py`). The rule is by exclusion: only keys that move the
  cursor or edit (arrows in both ESC [ and application ESC O forms, the ESC [ n ~ family, Alt-,
  other control keys) make the line unknown; every other escape sequence — the terminal's answers
  to tmux and the program (DA, the DCS version string, OSC colours, cursor reports), focus and
  mouse reports — is skipped whole. Listing the replies instead missed some, and on a real
  Claude the button never appeared. A target is left out only if it shares the desk's chain with
  the source: a chain of one sends nothing, and hid the button on a real desk.
- **Silence Argus** (the header's bell `#hush`, Settings → Interruptions; bells.js `hushArgus`/`paintHush`, `bells.silenced` server side; tests/test_hush.py and tests/browser/test_hush.py). `prefs.silent` is shared by every device: no toast, sound or system notification for a bell, and the server neither sends it to argus-bridge's computers nor to ntfy, and signs it `silent` for a page whose prefs are older. Bells are still kept, marked and in Needs you; a question's card still shows. Amber while on; on a phone the button shows only while silenced.
- **Bookmarks** (`app/bookmarks.py`, `/api/bookmarks`, `static/js/bookmarks.js` at `#/bookmarks` in the rail, tests/test_bookmarks.py and tests/browser/test_bookmarks.py). Web addresses (http/https only) with a title and a description, numbered like to-dos, in `bookmarks.json` beside the config (and the backup); the same address twice is one bookmark, its words updated (`already`). The agent key may read, add and PATCH (prefix) — MCP `bookmarks`/`bookmark_add`/`bookmark_set`, `argus-say bookmark add URL --note …` — "put it in the bookmarks with a short description"; forgetting one is the consent action `bookmark_delete`. Every change is announced `{what: bookmarks}` and open pages redraw. In the link tray a URL's star (`.traymark`) keeps it here; a path's star still pins a favourite.
- **Sessions: which agent, filtered by it, renamed where it is open** (counts.js `paintAgentIcon`, screens.js `paintKinds`, termpaths.js `renameOpenSession`; tests in test_agentstate.py and test_flows.py). Each row wears its agent's icon before the name (model and effort on hover); a chip per kind (Claude Code, Codex, …, Shell) narrows the list, kept in `prefs.sessionAgent`, repainted on `argus:agentstates` (the states arrive after the list). A session open full screen renames from the header's pencil, a double-click on its name, or a tap on it on a phone (no room for the pencil there).
- **A page that never starts says so** (index.html's last inline script, `window.__argusUp` set by main.js, tests/browser/test_boot_watchdog.py). A module that fails to load or link (a file caught half-edited) stops every module: argus-bridge's window stayed dark for good, its ⌘R living in plumbing.js. Now ⌘R is handled inline too until the app is up, and a page not up after 8 s reloads once by itself (`sessionStorage argus.bootRetry`), then shows the error with Reload, its words read straight from `/lang/<lang>.json`.
- **Dictation, and https beside http** (`static/js/dictate.js`, `app/certs.py`, `/api/https`, `/argus-ca.crt`, `start_https` in main.py; tests/test_https.py, tests/browser/test_dictate.py). The 🎤 (`dictateButton`, Web Speech API) sits in the line box and, where `canDictate()`, in a terminal window's title bar (typed, never sent); the browser allows it only in a secure context. Settings → Microphone and https (`secureMicRows`, `#/settings?at=securemic`): the system's dictation first; for a Chromium browser the `…://flags/#unsafely-treat-insecure-origin-as-secure` steps with what to copy (a page cannot open chrome://); and *Also on https*: Argus makes its own authority (10 years, `https/` beside the config, key never leaves) and a 397-day certificate for the machine's names, and serves the same app on `https_listen` **in this process** (a second uvicorn.Server, `lifespan="off"`, its socket bound by us — uvicorn binding a taken port SystemExits the whole server). The http address and the hooks (`tls_cert` unchanged) never notice. `--https PORT` turns it on for one run. The socket is non-inheritable and closed on stop (a terminal's tmux client once kept the port open). Pick a port the firewall lets through: on the first machine 8443 was blocked, 8083-8099 open. Headless Chromium has a native, refusing `SpeechRecognition`: a stand-in must replace both names.
- **"Got it, all"** (counts.js `seeEverything`): the tab strip and the Sessions screen, shown
  only while an agent waits or a bell is up; one POST /api/tmux/seen for every waiting agent.
- **A session made again under the same name is a new session** (agentstate `held`): keyed by
  window id *and* `#{session_created}`, because a new tmux server numbers windows from @0 again.
  Without it a recreated session inherited the old one's wait and its dismissal.
- **The dock** (wall.js `paintDock`, `entry.dockIt/undock`, tests/browser/test_dock.py). A window's – puts it
  in a bar along the bottom of its desk (`spec.docked`, kept with the desk): hidden, out of every layout
  (`arrange` filters hidden windows and leaves the dock's strip free), still running — a terminal's
  relayout skips a zero-size box, so tmux is never told it shrank. A chip (colour, kind, name; amber when
  its agent waits, counts.js) or `raiseWindow` (the rail, the window list, a path clicked) brings it back.
- **Put away the ones on the right** (viewers.js `awayToTheRight`/`rightOf`, the tab menu; tests/browser/test_away_right.py): a browser's "close tabs to the right", except every desk goes to the rail (`hidden`), a click away. Pinned desks stay; if the desk on screen is one of them, the one whose menu it was takes over.
- **Each `.deck` is `isolation: isolate`.** A window's z-index grows by one per raise with no
  ceiling, and outranked the desk card and every overlay on the page; contained, it cannot.
- **Desk tabs drag to reorder, and pin.** `reorderTab()` starts only once the pointer has
  travelled 8px, which leaves a tap (activate), a double-click (rename) and a hold (menu)
  alone; `slideInto()` FLIP-animates the neighbours so you can see what moved. The click
  that follows a drag is suppressed with a `data-dragged` flag, or the drop would also
  switch desk. The move/up listeners live on `window` and there is no `setPointerCapture`
  on purpose: reordering removes the tab from the document for an instant to reinsert it,
  and a captured element that leaves the document loses its capture — which stopped every
  drag dead after exactly one swap. `ws.pinned` keeps a desk at the front — `saveTabOrder()` sorts pinned
  first whatever the drag said — and a pinned tab loses its ✕: unpin it first.

- **Copying out of tmux.** A selection made with tmux's own mouse mode lands in a *tmux*
  paste buffer on the server, which the browser cannot see — that is what "copied 26
  chars" means. `/api/tmux/buffer` reads it back with `show-buffer` (never `capture-pane`,
  see above), and the copy button in the key bar prefers `term.getSelection()` and falls
  back to that buffer. The click is the user gesture the clipboard needs, so `copyText`'s
  execCommand path works on the plain-http LAN address where `navigator.clipboard` does
  not exist; if even that is refused, `showText()` hands the text over selected. OSC 52 is
  also honoured, which covers `set -g set-clipboard on`.

- **Learning the shortcuts** (shortcuts.js "learning them", tests/browser/test_learning_keys.py).
  `prettyKey` writes keys as the keyboard does (⌃⇧G on a Mac, where `ctrl` is Control — a user
  read "Ctrl" as ⌘ and got Chrome's find); `keyTargets()` maps each shortcut to its buttons for
  the tooltip suffix (on hover), the Ctrl-held KeyTips (letter only, chord by colour, legend) and
  the "next time: …" nudge after a mouse click (3 per action, `prefs.keyTaught`, 99 = used the key).
  Ctrl+Shift chords bound to a shortcut are taken in the capture phase even from a terminal —
  Got it, all never fired on a desk, where the focus is in a terminal; Ctrl+Alt stays the terminal's.
- **Translations are tested for what they leave in English** (tests/test_catalogues.py). The audit
  of 2026-10-09 found 126 Spanish and 148 French strings never translated, mixed terms (desk /
  scrivania, tarea for both duty and to-do), "tu" among the French "vous", and UI text that never
  went through t() at all (Grid/Columns/Rows, the System tiles, ON/OFF, units, the Since tab). Now:
  no it/es/fr value may equal its English key outside a short justified allowlist; every word of
  index.html's header and rail goes through markup.js; readiness notes come with `say` + `values`
  for the page to translate. Glossaries: it desk/agente/controllo/step/giro/termina (tu); es
  escritorio/comprobación/ronda/cometido (tú); fr bureau/vérification/manche/mission (vous, ’).
  Keys are written per keyboard (prettyKey), sizes per language (o/Ko/Mo in French).
- **Full screen** is the header's ⤢ button (`#fullscreen`), hidden where the browser has
  no Fullscreen API — an iPhone, notably — rather than sitting there doing nothing. The
  icon and title follow `fullscreenchange`, not the click, so leaving by Esc or F11 keeps
  them honest. The terminal needs no telling: the viewport resizing resizes its container.

- **Word documents go through pandoc** when the machine has it: `/api/file` answers with
  rendered HTML (`x-rendered: document`) under the same CSP sandbox as any other HTML, and
  `--embed-resources` inlines the figures so nothing is fetched. Missing, failing, or over
  12 MB of output falls back to the stdlib text extraction — pandoc is never a
  requirement. `find_pandoc()` also looks beside `sys.executable`, because a systemd
  service has a bare PATH and every tool here lives in conda.

- **A file opened from a desk stays in the desk.** `fileBrowser`'s `openFile` checks
  `live?.key === 'wall'`: on the wall the file becomes a window beside the one it came
  from, everywhere else (Files screen, phone) it takes the screen as before. `beside()`
  picks the side that *covers least*, not the widest one — on a full desk the widest side
  is usually where another window already is. Off with `openInDesk` in Settings.

- **Whether an agent is working or waiting is worked out, not declared** (`app/agentstate.py`,
  `GET /api/tmux/states`). An agent is a process named `claude`/`codex`/`gemini`/… (or a
  launcher's program; argv[1] after node/python) under the pane. Measured on Claude Code: while
  it works the pane redraws continuously — the spinner, ~700 bytes per half second, *including*
  while a tool runs — and goes quiet the moment it answers or asks, bar one small redraw every
  ~10s. So a 1 Hz sampler reads `#{window_activity}` and "working" means it advanced in most of
  the last few seconds; one lone advance is not enough. The sampler runs only while something
  reads the states (the browser asks every 3s while visible) and stops a minute after. `ps` is
  run with **`-ww`**: without it the command line is cut to `$COLUMNS` and an agent installed
  under a long path is never recognised (found by the tests, under pytest). Never probe this
  with a real agent and blind keystrokes: a dialog it shows can change the user's settings.

- **An agent with hooks is believed over its pane.** Measured 2026-10-01: a Claude in a long
  command left its pane still for minutes (read as *waiting*), then rang every time the
  command's output landed — "the LED at random". So Claude is wired with a third hook,
  `UserPromptSubmit` → `argus-bell start` (rings nothing, `bells.told`): from it until Stop or
  Notification the agent is *working*, whatever the pane does; after it stopped, only drawing at
  every one of four readings (`agentstate.busy`), 5 s on, counts as back at work. The pane never
  rings for a session that has told anything, nor for an agent whose end-of-turn hook is ours
  (`wiring.ringing_agents`, read by `main`; the tests' apps have none). Codex stays pane-watched:
  its notify is end-of-turn only. `wiring.wire()` wires *every* agent present — on 2026-10-01
  it added hooks to a Gemini nobody had wired; that was undone by hand.
- **One ring per turn** (`bells.NEEDS`, `tests/test_turns.py`). `done` and `asking` both mean
  "your turn" and fold into one bell per turn: a turn opens when the sampler sees the agent
  working, and the first of hook-or-sampler to say it stopped rings; the rest are answered
  `repeat: true` and ring nothing. Measured before: every Claude turn rang `done` (Stop) and
  then `asking` exactly 60 s later (its idle Notification). An agent with no hook now rings
  when the sampler sees it stop. The server runs the sampler **always** (`main` sets it, the
  tests' apps do not), so ntfy can reach a phone with every tab shut. A window's mark clears
  when its agent is working again. `argus-bell` now reads the notification text Claude and
  Gemini send on stdin ("needs your permission to use Bash"), with a 0.5 s limit.

- **Agents come back after a reboot** (`app/resume.py`, `tests/test_resume.py`). Every 30 s the
  server records which sessions hold an agent: folder, agent, the flags worth keeping, and the
  conversation — Claude's from its hook (`argus-bell` reads `session_id` from stdin; **not**
  `$CLAUDE_CODE_SESSION_ID`, which leaks into every pane of a tmux server started from a Claude
  shell), Codex's from the `rollout-…-<uuid>.jsonl` it holds open. Lost means *the tmux server
  changed* (pid:start_time, read with `list-sessions`, which needs no client), never just "the
  session is gone": one closed on a live server was closed on purpose. A tmux call that times
  out is not a dead server. The Sessions screen offers them back (`claude --resume <id>`,
  `codex resume <id>`, else a fresh agent in the same folder, said so). Claude's id is read first from its own
  `~/.claude/sessions/<pid>.json` (`sessionId`, checked against the pid's start time): a hook that never
  spoke left a session "not known", and a stale hook once gave a Claude a Codex id. Codex's: `codex resume <id>` in its argv, the rollout it holds open (only
  during a turn), else `codex_started` — the `rollout-<local time>-<uuid>.jsonl` begun within 10 s of the process's
  start, in its folder; the hooks' word last (they had given codex-genpat-paper another session's id). Kept in
  `agents-seen.json` beside the config; the browser harness runs it every second
  (`ARGUS_REGISTER_EVERY`) and forgets losses between tests.
- **Backups of the agents** (`app/backup.py`, Settings → Backup in `static/js/backup.js`, `/api/backup*`,
  tests/test_backup.py and tests/browser/test_backup_settings.py). The register covers a reboot; a broken disk or
  a lost machine took the conversations too. Every 10 min (`backing_up`, main only) into each chosen folder:
  `manifest.json` (the register's sessions, lost ones included), `home/<path>` for each conversation (Claude's
  `<id>.jsonl` + its `<id>/` folder, Codex's rollout), `argus/` (prefs, todo, favourites, labels, notes). Never
  the config or a key. A growing file is carried on when the copy is its prefix (last 4 KB compared). Restore puts
  conversations back only where missing or shorter, Argus's files only where absent, and the sessions on the lost
  list — Sessions then offers them as after a reboot. A folder inside the roots offers *Also on your computer…*
  (the argus-bridge sync sheet).
- **Restart an agent on the same conversation** (`POST /api/tmux/restart-agent`, `resume.restart`,
  `launch.respawn`, counts.js `restartAgent`, tests in test_resume.py and tests/browser/test_restart_agent.py).
  The pane's process is replaced (`respawn-pane -k`, the same login-shell line as `launch.start` via
  `pane_command`) by `claude --resume <id>` / `codex resume <id>` from the register's reading: the same
  session, folder and conversation, on the version and plugin installed now. Answers `{ask: working}`
  (it would stop mid-work; `force`) or `{ask: fresh}` (id unknown, a new conversation; `fresh`) with 200.
  In every agent window's ⋮ (shown where agentStates has the session), in the plugin dialog for Codex
  sessions behind (Codex has no reload), and to agents as the consent action `restart_agent`.
- **The folder of every agent Argus starts is trusted first** (`app/trust.py`, `launch.before_start` set by `main`, Settings → Agents `prefs.trustFolders`, `ARGUS_TRUST_FOLDERS=off`; tests/test_trust.py). Before `launch.start`/`respawn` (new session, restart, brought back, team) the answer to "do you trust this folder?" is written where the agent keeps it: Claude `projects[<folder>].hasTrustDialogAccepted` in `~/.claude.json` (or `$CLAUDE_CONFIG_DIR`; replaced only if no running Claude wrote it since the read), Codex `[projects."<folder>"]` in config.toml (or `$CODEX_HOME`; an existing answer kept), Gemini `~/.gemini/trustedFolders.json`. Only for an agent already set up here. Measured on Claude 2.1.337, isolated config, through `script` (no keys sent): a folder marked so opens with no question, the home folder too, and everything under a trusted folder is trusted.
- **Antigravity (`agy`), Google's CLI after Gemini** (2026-12-07: the Gemini CLI refused a personal account — "migrate to Antigravity"). From its reference (antigravity.google/docs/cli/reference/), not yet measured on a real install: a shipped launcher, `agy`/`antigravity` in agentstate.KNOWN, options in agentflags (`--mode accept-edits|plan|auto`, `--dangerously-skip-permissions`, `--model`, `--effort`, `--continue`), folder trust in `~/.gemini/antigravity-cli/settings.json` `trustedWorkspaces`, first prompt with `-i`. Hooks (2026-12-09, from the hooks.md agy ships in `~/.gemini/antigravity-cli/builtin/skills/agy-customizations/docs/`): a named hook `argus` in `~/.gemini/config/hooks.json`, PreInvocation → `argus-bell start`, Stop → `done`, each printing `{}` (wiring.AGY_EVENTS); argus-bell reads its `conversationId`, and resume brings it back with `agy --conversation <id>`. Measured: idle at its prompt agy redraws every 2-3 s, which the sampler read as work and rang "waiting for you" every few seconds — `agentstate.RESTLESS` needs drawing at every reading for it. Not yet: backup of its conversations (transcripts under `~/.gemini/antigravity-cli/brain/<id>/`), no event for "waiting on you", MCP (`~/.gemini/config/mcp_config.json`).
- **A screen that awaits before appending checks `renderSeq`** (router.js): two overlapping
  renders both emptied the view first and both appended, and Sessions showed twice.

- **A process can carry a label of your own** (System screen: the pencil on a process or a
  port). Kept on the server in `labels.json` beside the config, keyed by **pid and start
  time** (field 22 of `/proc/<pid>/stat`, read after the *last* `)` because the command name
  may contain spaces and parentheses) — so a recycled pid never inherits somebody else's
  note, and a label is dropped, and written out of the file, once its process has ended.
  `/api/system` and `/api/ports` carry `label` on every row (always present, "" when none);
  the process rows now also carry `pid` and the full `command`, since `java` alone is what
  made people ask. `POST /api/labels {pid, label}`; empty clears. Not an agent route.

- **Folder sizes are never computed on their own.** `/api/fs/usage` walks a tree only when
  the button on that row is pressed — a listing still reports directories as size 0, and
  nothing runs on hover, paint or scroll. The walk does not follow symlinks (a cycle would
  hang, and a link out of the jail would be counted), and stops at 400k entries or 20s,
  after which the answer is reported as "at least" rather than as a total. Same for a
  directory it may not read into: partial, and said so.

- **Shared edges are splitters.** `touching()` in `resizable()` finds the windows whose
  opposite edge sits within 12px of the one being dragged (and that overlap along it by
  more than 24px); they give up exactly what the dragged window takes, clamped so nobody
  goes under MIN_W/MIN_H. Both windows are saved on release — a pushed neighbour that is
  not persisted snaps back on the next visit. Note that with two windows touching, the
  handle on top belongs to whichever window is drawn last, so the same gesture arrives as
  `e` on one and `w` on the other; both paths are implemented.
- **Dropping into a gap.** `gapZone()` is offered between the wall's own edges (`aeroZone`)
  and the window under the pointer (`dockZone`): it walks the peers for the free rectangle
  around the pointer and previews it, so a window dropped in the corridor between two
  columns fills it exactly. Guarded by "walled and tight" — a window must bound it and it
  must be under 70% of the desk on that axis — or every drop into open space would resize
  the window being dropped.

- **Themes** (`app/themes.py`, `static/themes/` from `scripts/themes_build.py`, `static/js/themepicker.js`,
  tests/test_themes.py and tests/browser/test_themes.py). A theme is the CSS variables (`colors`) and
  xterm's theme (`terminal`, all sixteen) in one JSON; `type` sets `data-theme`, so the stylesheet's
  dark/light rules still apply. Worn = `prefs.uiTheme` + the whole theme in `prefs.themeCache`, which
  index.html's inline script paints before first paint (each value re-checked to be a colour).
  Colours are validated server-side to `#hex`/`rgb()` only — they become CSS in a page holding the
  token. termTheme: a window's look > the theme's terminal > the CSS variables. Import: iTerm2,
  Windows Terminal, VS Code. UI text never says "see the wiki" — `wikiLink(page, text)` (dom.js);
  test_wiki checks every linked page exists.
- **Preferences** live in `localStorage` under `argus.prefs`: theme, hidden files, sidebar,
  tree view, wall layout, per-session colours, font size, wrap.
- **Theme** is resolved in JS (including `auto`) onto `data-theme`, so the stylesheet has
  one palette block per theme and no media queries. An inline script in `<head>` replays
  the choice before first paint, otherwise a dark-theme user gets a white flash.
- **Session colours** default to a hash of the session name, so they are stable across
  reloads and devices with nothing stored; an override goes in `prefs.colors`.
- **The wall** (`#/wall`) tiles with CSS grid. Each terminal has a `ResizeObserver` on its
  own container, so changing layout re-fits and tells tmux the new size by itself.
- **Markdown** is escaped *before* `marked` parses it, and surviving links/images are
  re-checked — a hostile `.md` must not run script in a page holding the token.
- **Service worker** waits rather than calling `skipWaiting()`, so an update is announced
  and applied on request instead of reloading under someone's fingers. The announcement is the header's
  ↻ (`#updatenow`, dialogs.js `updateBar`), never a notice over the page: as one it sat on an agent's
  Do it and the team editor's Save (2026-12-22). On a phone it takes full screen's place. It only registers
  in a secure context: over plain http to a LAN address there is no worker and no install.

## Performance (the pass of 2026-10-14)

Measured on headless Chromium with the CPU slowed 6× and a 100 ms link, each fix with a test that
fails if it comes back. Before adding anything, keep these true:

- **Idle is idle** (`tests/browser/test_idle_cost.py`): a screen left alone runs < 0.3 s of script
  and < 120 style recalculations in 5 s. A MutationObserver must never write what it observes
  unless the value changed (the rail's fades did, 60 times a second: 4 s of CPU per 10 s).
- **Static files**: gzip + ETag/304 (`serve_static`); index.html is rendered with an import map
  giving every module a `?v=<hash>` address (cached for ever) and `modulepreload` for what app.js
  imports at boot (`booted_modules`). A module loaded with `import('/js/…')` is mapped, not preloaded.
- **JSON answers are gzipped** by `app/jsongzip.py` — JSON only, never files or streams.
- **JavaScript is served minified** by `app/minify.py` (esbuild from `npm ci`, `--keep-names`, source
  map beside it): 1.27 MB → 0.63 MB. Never committed minified; `minify: false` in the config or
  `ARGUS_ESBUILD=off` serves the files as written, and so does a machine without esbuild. Measured
  honestly: no faster at 20 Mbit/s (round trips dominate), 12% faster at 2 Mbit/s. The browser suite
  runs against the minified code whenever esbuild is installed.
- **Processes from /proc, once** (`app/procs.py`, shared 0.5 s): never `ps` in a request path where
  /proc exists. `list_sessions` is ONE tmux call (`;`-joined commands); per-terminal questions are
  batched (`/api/tmux/copymodes`, `/api/tmux/cwds`) — one request and one tmux call per round.
- **System's CPU%** comes from the previous /proc/stat reading; it sleeps only on the first.
- **Long listings** are drawn by `drawInBatches` (200 at once, the rest between frames) with
  `content-visibility: auto`; `list.finishRows()` before looking a row up by path. Icons and file
  pictures are cloned from one built copy; date formatters are made once.
- **Preferences**: never one key that grows with every desk — links are `links.<desk>`; a save sends
  the changed keys only, compared against a per-key serialised baseline.
- Server CPU was never the bottleneck (~1.5% with three tabs); the costs were in the page.

## Design notes

- **An agent's options, in words** (`app/agentflags.py`, `tests/test_agentflags.py`). The New
  session box offers permissions / model / effort / continue for Claude, Codex and Gemini, from
  a table here — filtered by the agent's own `--help` (login shell, ~2 s, asked with the
  versions and remembered per version), because flags change: Codex 0.153 has no `--full-auto`.
  The browser sends option names; the server builds the flags and 400s anything off the table.
  The browser harness has a stand-in `claude` launcher (conftest `FAKE_CLAUDE`) that answers
  `--help`; the launcher list there is four long.
- **Teams: agents on one goal, directed by the server** (`app/teams.py`, `tests/test_teams.py`).
  A reversal, made on purpose: Two agents and the wiki said Argus is only a *reader* and ships
  no orchestrator, and its minding ran only with a tab open. A team needs somebody to keep it
  going with the browser shut, and an answer that is not an agent's opinion. The director is a
  loop on the server (`directing_teams`, every 3 s, started by `main` like the sampler): it
  prompts a role (`launch.seed`), waits for that role's `@TURN … @END` in `TEAM.argus.md`, runs
  the **check** when the flow says so, and decides from the judge's verdict (OK / REDO / DONE /
  BLOCKED) or the check's PASS/FAIL. Gates: `ask` (a press per round), `auto` (stops on two
  failed checks in a row), `goal` (until DONE or the rounds); BLOCKED always asks. The check is a command line typed into the team's own tmux
  session `<team>-check` (`TeamIO.run_check`) — visible, stoppable, and only for the full token
  with `--allow-write`. Its exit code is written from inside a subshell *before* the `| tee`:
  `$?` after a pipe is tee's and PIPESTATUS is bash-only, so under zsh a failing check would
  have passed; and the command sits in a subshell of its own, so an `exit` in it ends only that.
  Side effects go through `io`, so the state machine is tested without tmux; one test runs a
  whole team through the API with stand-in agents that answer by appending their turn.
- **A team is a graph** (`teams.check_graph`, `static/js/teamgraph.js`, `tests/test_teamgraph.py`).
  Nodes are `agent` / `check` / `join` / `end`; arrows carry a condition (`always`, PASS/FAIL,
  OK/REDO/DONE/BLOCKED). Parallel branches start together, a `join` waits for every arrow in,
  and returning to a step already run this round starts the next round — that is the whole
  notion of "round". The six templates are just graphs (`_g`), and so is a model saved from the
  sheet (`prefs.teamModels`, stripped of sessions by `bare()`): the server validates whatever
  comes, so the editor can offer anything. Two traps found by the tests: removing a step wired
  its predecessor into itself (`always` self-loop = a team that never stops; refused on both
  sides), and arrows between the same two steps (OK *and* REDO back to the executor) drew one
  on top of the other until `drawGraph` merged them into one labelled "ok · redo". Each agent
  and each check has a session `<team>-<node>`; a worktree is per node (`team/<team>-<node>`),
  which is what lets a Tournament's two executors try different things in one repository.
- **Teams v2: an agent reports through a call, not a block in a file** (2026-10-07,
  `Director.task/done/expecting`, `tests/test_teams.py`). Appending `@TURN … @END` by hand in an
  exact format was the most fragile thing in a team. Now `GET /api/teams/task` gives the agent its
  task, structured, and `POST /api/teams/done` takes its report — validated (its turn? reported
  already? a judge without a verdict?) and written into the log *by Argus*, in the same `@TURN`
  form, so the log and `parse_turns` did not change and an agent with no tools still works by
  appending. Reached as MCP `team_task`/`team_done`, as `argus-say task|turn`, all on the agent
  key (AGENT_ROUTES is 22). The plugin adds the `argus-team` skill and the **Stop guard**
  (`plugin/bin/argus-stop`): it asks `/api/teams/expecting` and, while the turn is unreported,
  answers `{"decision":"block","reason":…}` — Claude and Codex 0.160 both carry on with the reason
  (measured with `claude -p --plugin-dir` and an isolated `CODEX_HOME`). At most twice per turn
  (`running[nid]["held"]`), so an agent that cannot report is never held for ever; otherwise it is
  `argus-bell done`. A report's lines starting `@TURN`/`@END` are defused with a leading space.
- **Hooks and the client find Argus from the config**, `listen` and `tls_cert` → https on
  loopback without certificate checks (`_loopback_tls`, `curl -k`). They assumed
  `http://127.0.0.1:8090` until plugin 0.1.7, and an Argus on https never heard a ring.
- **A team as Mermaid** (`app/teammermaid.py`, `POST /api/teams/mermaid`,
  `tests/test_teammermaid.py`). A flowchart subset: `id[role]` agent ("judges" in the label makes
  a judge), `id{{command}}` check, `id{join}`, `done`; `-->|PASS|`, `|OK, REDO|`, chains and `&`;
  `%% start:`. A check's `of` is the one agent pointing into it. What a diagram cannot say (duty,
  worktree, reads) is kept from `base`, the team being edited. Every template survives the round
  trip (tested). Edit as text has Mermaid and YAML tabs and draws the graph while you type; that
  sends `preview: true`, which answers 200 `{error}` instead of 400 — the browser harness counts
  every 4xx as a failure, and a half-typed line is not one.
- **An agent designs a team, the person starts it** (`teams.propose`, `teammermaid.read_team`,
  `POST /api/teams/check|propose`, MCP `team_check`/`team_propose`, `argus-say team-check|
  team-propose`, the plugin skill `argus-team-author`, `tests/test_teammermaid.py`). Check is read
  only and always 200 (`{ok, error}`). Propose writes `<folder>/team.yaml` with a first line
  `# proposed by <session> through Argus` — the marker that lets a later proposal replace it,
  while a team.yaml without it is the person's and is refused (409) — and rings `asking` with
  `team_proposal` on the bell; its toast opens Team on the folder (`openProposedTeam`, wall.js,
  through `#/wall` when elsewhere), where the folder's team.yaml is the chosen card. An agent key
  can do both (AGENT_ROUTES 24) and still cannot start a team. A proposal is also *listed*
  (`teams.Proposals`, `proposals.json`, `GET /api/teams` → `proposals`): a dashed line over every
  desk and a "proposed" card first in Team, until a team starts in that folder, it is dismissed, or
  the file loses its first line — a missed six-second toast left it findable only by typing the folder. The skill's examples are checked by
  the tests. Found on the way: `measureFurniture` counted the desktop's side rail as a bottom bar,
  so every toast on a desktop was drawn above the screen (`tests/browser/test_toast.py`).
- **What an agent may do with the person's OK** (`app/consent.py`, `POST /api/agent/request`,
  MCP `request`/`request_status`, `argus-say request`, `tests/test_consent.py`). The agent key stays
  narrow; an action on `consent.ACTIONS` (start_team in a desk, team_go/pause/stop, kill/rename a
  session, start_agent with no questions, remove_worktree, todo_delete) is *requested*: planned and
  put into words first (400 with the reason, nothing asked, when it cannot be done), then an ask
  with Do it / No, and on Do it carried out through the app's own routes over
  `httpx.ASGITransport` with the full token — every check, the jail and the journal still apply.
  Settings → Agents (`prefs.agentsWithoutAsking`, never writable by an agent key) and
  `agents_without_asking` let listed actions through at once — *any* of them, the dangerous ones
  (`consent.DANGEROUS`, marked red) included: asked for on 2026-10-08 ("it must be possible
  to bypass it"). A team started this way is announced `team-started` with its desk, and the pages
  put its windows there. `start_team` finds the team by name: a proposal, a model in
  `prefs.teamModels`, a template, the folder's team.yaml; launchers are described *with versions*
  (without them nothing is recognised as an agent). The `argus` skill and the wiki's
  What-an-agent-can-do carry the table; a test fails when an action or tool is missing from them.
  `GET /api/plugin` also lists `behind` — sessions still on an older plugin — which Alt+V and
  Settings show after an update, with the reload: updating alone left every open session on the old one.
- **A desk made on the machine survives a page that never saw it** (`prefs.keep_unseen_desks`,
  test_prefs.py, test_desk_by_name.py). A page PATCHes `workspaces` whole; one that missed the
  `desk` announcement (made with show off, or Argus restarted under it) deleted an agent's desk
  with its next save — reported as "made the desk pippo", then gone. A save of the desks now carries
  `known: {workspaces: [ids the page had]}`; the server keeps desks the page never knew
  (renumbered if the page reused the id) and answers them, and the page adopts them. The bell
  stream also re-adopts on every (re)connect. Pending consent requests are in `GET /api/teams`
  (`requests`) and drawn over every desk with Do it / No until answered.
- **Which session am I, with a bare environment** (`tmux.session_of_pid`, `GET /api/tmux/whoami`,
  `Argus.me()`, the hooks' fallback). Codex starts its MCP servers (and maybe hooks) without
  TMUX/TMUX_PANE: on a real team `team_done` could not say whose turn it was and the trader fell
  back to writing the log. Order: ARGUS_SESSION (set, with `tools/` on PATH, by `launch.start` after
  the login profile), tmux display, then Argus walks /proc parents to a pane pid of *its* socket.
  Codex's `approval_mode` values are auto | prompt | writes | approve ("approve" = allowed, what
  "always allow" writes). **Before you start** (app/readiness.py, `GET /api/teams/ready`): plugin
  missing/old, Codex asking before the team tools (fix writes approve, keeps a copy), Codex hooks
  never heard (no Stop guard), Gemini, a shell — said in the Team sheet with fixes.
- **Pause, Stop, Reset, Restart** (`teams.read_reset/reset_plan/do_reset`, `Director.reset`,
  `restart_team` in main.py, tests/test_reset.py and the browser restart test). A team declares
  `reset: {files, run, log}` in its file (kept in the graph); Reset (stopped teams only) deletes
  exactly the resolved files — inside the folder, never .git/team.yaml/the log, symlinks out
  skipped — archives the log by default, runs `run`. Restart = stop, end its sessions, reset,
  forget, POST /api/teams again with the stored `spec` and the **same id** (the window keeps
  watching), re-reading `spec.file` when the team came from a team.yaml. The UI and the consent
  requests (team_reset/team_restart, asked unless ticked) show the resolved list first. A restart
  also closes the windows of ended sessions on the team's desk (`tidy_desks`), sparing the team's
  own — they come back on their turn; the answer carries `tidied`.
- **The file browser as a file manager** (`static/js/picking.js`, `popMenu` in dialogs.js,
  `fileItems/manyItems/deleteEntries/moveEntries` in filerows.js, tests/browser/test_picking.py).
  Rows, tiles and tree rows are `pickable` (`data-pick`, `_entry`); `attachPicking` on each
  `.panelist` handles Ctrl/⌘/Shift+click in the capture phase (choosing never opens), a dashed
  band from empty space (the list has padding-bottom for it), Ctrl+A/Escape/Delete for the
  listing last touched (never in inputs, terminals or dialogs). Right-click / long press opens
  the actions as a menu at the pointer on a fine pointer (the sheet on touch); on a chosen file
  it is the selection's menu. `.danger` on a menu item needs `.popmenu` specificity — the global
  `button.danger` is a filled red block.
- **Pinned windows, gone windows, a team's layout.** `spec.pinned` (kept in the desk) makes
  `arrange()` leave a window and tile the others in the largest free side around it. *Close N
  gone* in the toolbar; `POST /api/desks/gone` (agent key, MCP close_gone_windows) takes them off
  the prefs and announces `gone-closed`, and pages close those windows themselves (or a page's
  next save would put them back). A team's `layout` (Team sheet → Arrange the desk) rides on its
  `started` announcements and re-arranges its desk as each agent arrives. Sessions shows a
  team badge per session and a button per team that filters and ticks its sessions.
- **The team file's JSON Schema** (`docs/team.schema.json`, draft-07 for the editors; served at
  `/team.schema.json` and on the site). `teams.to_yaml` and `propose` put the yaml-language-server
  line first; `teams.schema_errors` (optional `jsonschema`) feeds `teammermaid.warnings`, with the
  messages put in words (did you mean…). tests/test_team_schema.py keeps schema keys == reader keys
  (TOP_KEYS, STEP_KEYS, GATES, RESET_LOG) and runs every template, skill and wiki example through it.
- **The team editor** (`app/teamlint.py`, `POST /api/teams/lint`, `GET /api/teams/vocab`,
  `static/js/teameditor.js`, tests/test_teamlint.py and tests/browser/test_teameditor.py). Every
  problem with line/col/end and `error|warning`, and a `fix` (a range + text) where the answer is
  obvious: syntax (the parser's mark; an unclosed `{` is placed where it opens, not where the parser
  gave up), shape (the schema, by teamlint's **own draft-7 subset checker** — `jsonschema` lives in
  `~/.local` here, which a test's HOME hides, so the editor lost every enum/type error under the
  harness; tested to agree with jsonschema on every template and on mutations), names that point at
  no step, `check_graph`, `warnings`, duplicate keys and arrows. Errors are placed on YAML nodes by
  walking `yaml.compose`. The editor is a textarea over a `pre` (same font/padding/line height),
  never CodeMirror (needs a bundler); completion from the schema, graph ↔ line both ways. Used by
  Edit as text (Apply disabled while errors) and by `viewers.editor()` for any team file
  (`isTeamFile`: team.yaml/team.yml/*.team.yaml or the schema line), whose Save asks once more with
  errors left; a team file being read gets `teamFileCard` (status, graph, Open in Team).
  `team_check` (and MCP) now carries `problems` too.
  **Both ways** (`teamlint.convert`, `/api/teams/convert`, `/api/teams/save`): a team.yaml edited
  in the Diagram tab is saved back as YAML with the old file as base — duties, worktrees, reads,
  gate, rounds, permissions, reset kept (to_yaml knows no gate/rounds; convert puts them back). A
  `.mmd` is a team only if `looks_like_team` (`%% name:`, a check, done, judge, a result label) —
  every flowchart in someone's docs must not grow a team card; its card offers Save as team.yaml,
  which answers 200 `{exists}` rather than 409 (the harness counts every 4xx) and resolves an
  existing team.yaml through the jail (a symlink out is 403).
- **The drawing canvas** (`static/js/teamcanvas.js`, `tests/browser/test_teameditor.py`, Team's
  *Draw or write* and the team-file editor). A palette (agent, judge, check, join, done) dropped on a
  step (after), an arrow (between: a check also sends FAIL back, a judge REDO back to the worker)
  or empty space; arrows pulled from a `.tgport`; an inspector; Delete; undo/redo. Layout stays
  automatic (`drawGraph(..., {editable})` adds ports, `.tghit` targets and `data-id`s). Every change
  → `POST /api/teams/convert {graph, to, base}` (`teamlint.from_graph`, the base keeps
  goal/gate/rounds/permissions/reset) → the editor's text. Two traps: reading back the text the
  canvas just wrote re-laid the graph under the mouse (`wrote` skips it; `set` compares `canon`, the
  same team in another order is not a change); and a stage that scrolls makes `_center`'s
  scrollIntoView move the first target while measuring the second — the svg is scaled to fit, and
  the tests measure with `box()`. The canvas is locked while the typed text does not read.
- **A check's line can be spoiled; a check that never started is noticed** (`TeamIO.run_check`,
  `Director._check_alive`, tests "junk" and "never_started" in test_teams.py). 2026-10-08: a browser
  terminal's late DA answers (ESC[?1;2c, ESC[>0;276;0c, 276 = xterm.js) reached the check's shell as
  keys, readline left `1;2c0;276;0c` on the line, the check typed after it began `…0ccd`, the &&
  skipped all, and the director waited 15 h for an exit file. Now: `send-keys C-u` first (only for
  checks — seed also types into agents' boxes), the line opens with `: ;` and closes with `; :`.
  And past CHECK_LOOK_AFTER (30 s), every 10 s: nothing running under the pane's shell
  (`tmux.has_children`) and no exit file → no log (tee makes it at once) = never started → typed
  again once, then waiting-you; a log = stopped by hand → waiting-you, not retyped. Never by
  elapsed time: checks may run for hours. Typing (not respawn-pane) is kept on purpose: the line
  runs in the person's interactive shell, with their rc and conda.
- **Old hand-made copies of the commands** (`app/toolcopies.py`, `old_tools` in /api/version,
  `POST /api/tools/link`, Alt+V `oldTools`, tests/test_toolcopies.py). A link into tools/, the
  installer's launcher ("Written by install.sh") or an identical copy is fine; anything else named
  argus-say/-bell/-mcp/-where/argus_client.py/argus_mcp.py on PATH, ~/.local/bin, ~/bin or beside
  sys.executable is reported; plugin caches are skipped (pluginstate's job). With a PATH passed in
  (tests) only that is searched — a first version also searched conda's bin from a test and
  relinked the real ~/miniconda3/bin/argus-say (restored from its backup). The browser harness sets
  ARGUS_OLD_TOOLS=off.
- **Quiet teams** (`bells.quiet_team`, tests/test_quiet_teams.py). An agent of a live team whose
  spec does not say `quiet_agents: false` (the sheet's *Ring me when each agent ends its turn*,
  the request's `ring_turns`) rings nothing at the end of a turn (hook done/asking, the sampler's
  watch ring) and its wait is `seen` in /api/tmux/states — "Got it, all" lit at every turn of an
  autonomous team (2026-10-10). A permission (PERMISSION regex on the bell's text) still rings.
- **The rail** has a *Folders* section (`paintRailFavs`: every favourites list, deduped; drawer on
  a phone) and scrolls with no scrollbar: `paintRailFades` toggles a top fade and a bottom pill
  (*↓ N more*, scrolls a page), the bottom one held against #sidetoggle by `--sideh`.
- **How a verdict moves a team** (`Director._finished`, the audit of 2026-10-07, tests in
  test_teams.py "verdicts the audit found ignored"). A non-judge's turn is `always`, except
  BLOCKED, which anyone may say; BLOCKED follows only `if BLOCKED` arrows, else waits for the
  person (Continue: OK, else REDO, else always). A judge's DONE with no `if DONE` arrow ends the
  team — unless its `always` arrows all go into joins, and a join whose judges all said DONE ends
  it (Write's two critics). `auto` stops at two failed checks in a row; `goal` does not (rounds are
  its limit) — they used to be identical. team_check warns (never refuses) of arrows that cannot
  fire and YAML keys not read; Mermaid ids are lower-cased with `_`→`-`.
- **The documentation is tested** where it can be: `tests/test_wiki.py` (with the wiki cloned at
  ~/argus.wiki) checks every link and #anchor, image branches, and that the wiki's API-reference
  page is what `scripts/apiref.py` generates from docs/openapi.json; test_surface.py, the
  consent test (every action and tool in the `argus` skill and What-an-agent-can-do) and the
  skill-examples test do the rest. After changing a route: `python3 scripts/openapi.py`, then
  `python3 scripts/apiref.py ~/argus.wiki/API-reference.md`, and push the wiki.
- **The sheet up front is goal, shape, folder** (and the check when a step needs one). Who runs
  each step, permissions, gate, rounds and the file/pack buttons are under a `<details>` "More",
  opened by itself when there is no agent or a start is refused. Four cards (`FRONT`) plus yours,
  "N more…" for the rest, never hiding the chosen one. The sheet is pinned to the top: centred, it
  moved as the roles arrived and a test's click on the goal landed on a card.
- **`argus-mcp`, Argus as MCP tools** (`tools/argus_mcp.py`, `tests/test_argus_mcp.py`). Stdio
  JSON-RPC, standard library, every tool one call through `argus_client` on the agent key — no
  new power. `who ring ask relay launchers start_agent teams worktree prompts`. The agent key
  gained `GET /api/teams` (read only; test_agent_key.py holds the count of routes), and lost
  something it had by accident: starting an agent with a `danger` option
  (`--dangerously-skip-permissions`) is 403 for it (`agentflags.dangerous`). The session a ring
  comes from is `tmux display-message -p -t $TMUX_PANE '#S'`. Checked with a real headless
  `claude -p --strict-mcp-config --mcp-config …` against a throwaway Argus: who, relay, ring.
  Nothing on stdout but messages, or the client breaks.
- **The Argus plugin** (`plugin/`, `.claude-plugin/marketplace.json`, `tests/test_plugin.py`).
  Hooks (UserPromptSubmit/Stop/Notification/PermissionRequest → `argus-bell`) plus `argus-mcp`,
  installed from the agent: `/plugin marketplace add andreaderuvo/argus`. **Codex 0.160 reads the
  same plugin** (`.claude-plugin/plugin.json`, `hooks/hooks.json`) and has Claude's hooks
  (`~/.codex/hooks.json`, same events and stdin JSON) — measured on an isolated `CODEX_HOME` with
  `--dangerously-bypass-hook-trust`; without it a hook runs only after a person reviews it in
  Codex, which is why `notify` stays wired too. Codex does **not** expand `${CLAUDE_PLUGIN_ROOT}`
  in `.mcp.json` (it does in hooks): hence the `sh -c` that falls back to its plugin cache.
  `plugin/bin/` holds *copies* of tools/ (an installed plugin is copied; links would dangle) —
  tested identical. `wiring.plugin_enabled` makes Settings say "the Argus plugin". Probes of real
  agents: `claude -p --plugin-dir`, isolated `CODEX_HOME` with a *copy* of auth.json deleted after;
  `claude plugin init` writes into the real `~/.claude/skills/` — do not run it to "see a layout".
  `argus-bell` signs a bell with the tmux session only inside tmux: outside, `tmux display` named
  the most recent session of the default server.
- **A desk by name** (`POST /api/desks`, `ensure_desk`, MCP `open_desk`, `launch(desk="pippo")`,
  `tests/browser/test_desk_by_name.py`). The one place the server writes into the desks: it makes
  the *empty* desk in the preferences (once, however many pages are open — each page making it
  would give one per page) and announces `{what: "desk"}`; pages adopt missing desks by id
  (`adoptDesks`, serialised) and switch to it. Windows still go in from the page, on `started`
  with `desk_id`. A doc with no desks yet gets "Desk 1" (id 1) too, or the new desk would take
  the number a browser gives its first. On the agent key (the route guard in test_agent_key.py holds the count).
  `folder` on a desk that exists *changes* its folder (`set_desk_home`, announced as `{what: desk,
  home}`; `adoptDesks` takes it). A team started in a desk gives the desk its folder when it has
  none (`desk_folder`: true always, false never).
- **Two agents was folded into Teams** (2026-10-06). Its button and `pairSheet` are gone; its
  patterns are the templates *Build and review* and *Split the work* (two executors at once in
  the same folder, each on the files the planner gave it, no worktree). What reads an existing
  pair stays — the desk card on `BRIDGE.argus.md`, the REDO loop, Also's "partner first" — so a
  pair started before keeps working; there is just no way to start a new one.
- **Notes** (`app/notes.py`, `static/js/notes.js`, rail → `#/notes`, tests/test_notes.py and
  tests/browser/test_notes_window.py). Sublime-like: the list (latest first, filter, count), the text with
  line numbers (Wrap on by default: each line measured in a hidden mirror so its number stands as tall
  as its rows), Write/Both/Preview with `renderMarkdown` (mermaid fences drawn; a Diagram menu of
  starters, block-beta included), saved 700 ms after typing. Plain .md files in `notes` beside the
  config (`notes_dir`): Argus's own folder, so no `allow_write`; names are one file name, symlinks
  refused, deletes into `.trash`. A write carries `base` (the mtime read): changed meanwhile → 200
  `{conflict, note}` and a Keep mine / Take theirs banner, never a silent overwrite. On the agent key
  (MCP `notes`, `note_read/new/add/write/rename/delete`, `argus-say note …`; PUT/DELETE allowed there
  only). The module is imported on first visit; an error in it lands in the router's catch, not the
  console — the harness does not see it, so test the screen itself.
- **To-do deadlines and reminders** (`app/todo.py` due/remind/reminded, `remind_todos` + `reminding`
  in main.py every 30 s, `static/js/todowhen.js`, tests/test_todo_reminders.py and
  tests/browser/test_todo_deadline.py). `due` is local "YYYY-MM-DD[THH:MM]"; a day alone rings from
  09:00 and is late after 23:59. A reminder rings once (`asking`, so ntfy), again only if due/remind
  move. Calendars without accounts or SMTP: a Google Calendar template link and an .ics built in the
  page (floating local times, VALARM). `el()` now skips null/false children — it used to print "null"
  on every to-do not moved by an agent.
- **Needs you** (`app/needs.py`, `GET /api/needs`, `static/js/needs.js` at `#/needs`, first in the rail,
  tests/test_needs.py and tests/browser/test_needs.py). What is open *now*, read off what keeps it — open
  asks (a consent request is an ask with Do it / No), teams `waiting-you`, agents waiting and not seen
  (not twice: an agent with an open ask is its ask), proposals, to-dos rung or late — ordered by kind,
  longest waiting first; each answered in place. Nothing stored. The count rides on `/api/tmux/states`
  (`needs`), so the rail's badge costs no extra request; always amber. Agent key may read it (36
  routes), MCP `needs`, `argus-say needs`. Since is the other question (what happened).
  Also a panel beside the page (`#needpanel` in `#shell`, `applyNeedsPanel`, `prefs.needsPanel`
  off|left|right, `needsPanelLast` for Ctrl+Alt+I): placed by `order` and the grid columns of
  `body.needleft/needright` (with `body.side` too). The screen and the panel share `needsBoard`.
- **A team's Chat** (`teams_chat_of` in main.py, `GET /api/teams/{id}/chat|diff`, `app/turndiff.py`,
  `static/js/turnchat.js`, tests/test_team_chat.py and tests/browser/test_team_chat.py). The log's turns
  as messages; checks as PASS/FAIL cards; an agent's turn with what it changed. The director takes a
  picture of the node's folder at `_start` and when the turn is read (`team["changes"]`, matched to a
  turn by who + nth): a git tree written through a **temporary index** (copy of the real one, `add -u`,
  untracked ≤ 1 MB not ignored, `write-tree`) — the repo's index/refs/stash are never touched while an
  agent works there. The team's own log is left out of the diff. `data-*` and `aria-*` given to `el()`
  are properties, not attributes: set `dataset` / `ariaExpanded` instead.
- **argus-bridge: a folder kept in sync with a computer** (`app/syncapi.py`, `static/js/syncsheet.js`,
  tests/test_syncapi.py and tests/browser/test_sync_sheet.py; the client is its own public repo,
  `andreaderuvo/argus-bridge`, Rust + Tauri, released by CI on a `v*` tag). A folder's menu → *Sync to
  your computer…* makes a key `as_…` for that folder alone (hashed in `sync-keys.json`), shown once
  inside an `argus-sync://pair?…` link. The key reaches `/api/sync/hello|manifest|file|dir` only, under
  that folder only; `/api/sync/keys` (make, list, take back) is for the full token. A write needs
  `base` to match what the client last saw (else 409, kept as a conflict copy by the client), obeys
  `max_upload_bytes`, lands through a part file; a delete goes to a trash beside the config.
  **Never a mass delete through a key** (2026-11-09: a folder moved on the Mac, the 0.1.6 engine made the
  old place again, empty, and deleted 14,503 files of valeferri in nine seconds; 407 of a presentation on
  2026-10-20 — all recovered from `sync-trash/<key>/`): past `DELETE_BURST` deletes in `DELETE_WINDOW` a
  key's deletes are refused (409) for as long as the server runs, and the client (0.1.7) never re-creates a
  synced folder that is gone and holds a round that would empty the folder or delete a quarter of it. The
  client is Rust because it is installed on people's own computers, without admin: one binary, no
  runtime, small installers.
- **A path hovered in a terminal offers its folder to argus-bridge** (termpaths.js `showSyncChip`, tests/browser/test_path_sync_chip.py). xterm's link `hover`/`leave` put a chip at the end of the path (before it when there is no room); a file offers the folder holding it (`folderOf`). It waits 450 ms after the link is left, so the mouse can reach it; scroll or wheel hides it. Fine pointers only; `prefs.pathSync` (Settings → Files). Opens `syncSheet`.
- **Your computers, through argus-bridge** (`app/computers.py`, `static/js/computers.js`, argus-bridge's
  `core/src/computer.rs` + the app's "This computer"; tests/test_computers.py — a Python stand-in, and
  the real client when `~/argus-bridge/target/debug/argus-bridge` is built — tests/browser/test_computers_ui.py).
  One bridge WebSocket per computer (`ac_` keys, opening `/api/computers/bridge` only), channels `cdp`,
  `pty`, `run`. The computer's switches (browser / terminal / actions, all off by default) are enforced
  on the computer and here. The browser: a loopback `websockets` server per computer answering only
  `/devtools/browser/<secret id>` and target paths, never `/json` (a shared server's other users).
  Terminal: `/ws/computer/<id>`, the tmux terminal's protocol, so `attachTerminal(…, { socket })`
  draws it in a `pc` window. Agents: `GET /api/computers` (agent key, 37 routes), MCP `computers`,
  consent `computer_run` (dangerous; result carries code + output; capped 170 s by the consent client).
  **The browser as the agent's own tools** (`tools/argus_browser.py`, MCP `browser_open|look|click|type|eval|tabs`,
  `argus-say browser …`, tests/test_argus_browser.py): stdlib WebSocket + CDP, the endpoint asked of Argus at every
  call, one tab per session remembered in ~/.cache/argus/browser. `look` numbers what can be clicked
  (`data-argus-n`) and returns a JPEG as an MCP image block. Added because a Claude asked to use the browser
  answered with SSH tunnels: the address alone was not enough; the primer, the MCP instructions and the global
  CLAUDE.md/AGENTS.md now say "never ask for tunnels".
- **argus-bridge's Argus window signs in by itself** (`computers.window_key`, `POST /api/computers/window-key`,
  computers.js `windowSwitch`, test_computers.py, argus-bridge `computer::window_key`). The computer's `ac_` key
  opens its bridge and this one route: a device key `<name> (argus-bridge)` minted at each Open, the previous
  revoked, never written on the computer (handed to the page in `#token=`). Revoked when the computer is forgotten
  or its switch (Settings → Computers, on by default) is turned off. A device key cannot add or revoke devices.
  Given only to the computer itself: its bridge connected and the request from the bridge's own address
  (`Link.address`); the bridge taken over from another address while still connected rings `asking`. argus-bridge
  0.1.32 keeps the `ac_` key in the system's keychain, the file holding no secret.
  A device key may make sync keys (2026-11-30: *Make the link* was 403 in that window): `by` records the device,
  or the computer when it is a window key (they rotate at each Open); revoking the device / forgetting the computer
  takes them back (`syncapi.revoke_made_by`).
- **A browser is remembered by the server too** (`/api/remember`, in the auth gate, `tests/test_remember.py`).
  localStorage is the page's copy, and a phone loses it (Safari clears script storage after
  seven days away; a link opened from a chat lands in that app's own browser). After a token
  works, the page POSTs it and the server sets `argus_keep_<port>` — HttpOnly, SameSite=Strict,
  Path=/api/remember, 400 days, rolled on every visit. With no token, the page GETs it back
  before showing the token screen. The cookie opens nothing else; only a full or a device key
  is kept, never a watcher's or an agent's; a key that stopped working is dropped, and sign-out
  forgets it. "Nothing remembered" answers 200 `{token: null}`, not 401 (the harness counts
  every 401 as a problem). Different addresses (IP, hostname, Tailscale) are still different
  sites to a browser: each remembers on its own.
- **Auth must be raw ASGI.** Starlette's `BaseHTTPMiddleware` never sees WebSocket
  connections, and the terminal is a WebSocket. Closing before accept makes the handshake
  fail with an HTTP error instead of upgrading.
- **`os.path.exists`, not `Path.exists()`** in the jail: on Python 3.13 the pathlib one
  propagates `PermissionError`, which would turn a 403 into a 500.
- **PTY**: `pty.openpty` → set winsize on the slave → `fork` → `os.login_tty` (3.11+) →
  `execvpe`. Without a controlling terminal tmux refuses to attach. A reader thread does
  blocking reads into a bounded `asyncio.Queue`, so a slow client backpressures the PTY
  instead of ballooning memory.
- **Resize**: the plan's `grouped_attach` idea does not work — grouped sessions share their
  windows and therefore their size. Replaced by `resize_policy: adapt | preserve`, where
  `preserve` attaches with `-f ignore-size` so other clients keep their geometry.
- **Two clients, one window**: tmux draws a window at one size and, with `window-size
  latest`, hands it to whoever acted last — it has no idea who is actually looking. So the
  size is *claimed*: the browser resends its size on `focus`/`visibilitychange`, and the ⤢
  button forces the same thing on demand. The lock button next to it sets `ignore-size` on
  that one live client with `refresh-client -t <tty> -f ignore-size` (release it with
  `-f '!ignore-size'` — `-f ''` looks right and silently does nothing), which is "watch
  without disturbing the desk". The client's tty comes from `os.ttyname(slave)` at spawn.
- **A link broken over rows by the program** (`static/js/linejoin.js`, a leaf tested in Node by
  tests/test_linejoin.py; tests/browser/test_broken_links.py). Claude Code and Codex write a newline +
  indent where a long URL or path meets their width, so nothing is `isWrapped`. Two rows are joined when
  the upper one ends link-shaped and the lower carries straight on (not a capitalised sentence), and
  either the upper reaches the program's edge (the widest nearby row, at least half the terminal) or —
  Codex breaking after a `/` — the lower's first piece would not have fitted beside it. `logicalLine` returns `cells` (row, col per
  character) so the link is underlined and opened from either half; a path crossing a join is also
  asked about in its pieces, the whole preferred. The tray harvests from the same joined lines.
- **`#/show?s=<session>` brings a session's window forward** (router.js, `showSessionWindow`,
  tests/browser/test_show_session.py): its desk made the one on screen, else the session full screen; the
  address becomes the desk's. argus-bridge (0.1.34) opens it when a bell's notification is clicked on a Mac —
  every bell says which Argus it rang on, and the click opens that Argus's window on that session.
- **A sign-in that comes back to this machine** (`static/js/signin.js`, `POST /api/signin/finish`,
  tests/test_signin.py, tests/browser/test_signin_sheet.py). `codex login`, `gh auth login`… print a link whose
  `redirect_uri` is http://localhost:<port>/ on *this* machine; opened elsewhere, the browser returns to its own
  localhost and the CLI waits for ever. A clicked link with such a `redirect_uri` opens a sheet instead: the port
  is forwarded to every connected argus-bridge computer first (the return just arrives), and the address the
  browser ended on can be pasted — the server GETs it on 127.0.0.1, loopback only.
- **Clickable paths**: `app/paths.py` + `linkPaths()` in the frontend. Hovering a line
  sends its path-shaped words to `POST /api/fs/locate`, which answers only for what the
  jail would serve — so it cannot be used to probe the filesystem. Relative paths resolve
  against `#{pane_current_path}` of the session, absolute ones against nothing. A phone
  has no hover: a 500 ms press opens whatever is under the finger. Clicking works even
  with tmux `mouse on` (xterm's linkifier is not gated by mouse reporting); the wrapped
  case is handled by rebuilding the logical line across `isWrapped` rows. Opening a path
  also *points* the filesystem at it, the way VS Code's "Reveal in Explorer" does: the
  sidebar when it is open, otherwise the first browser window. A flat listing moves to
  the containing folder, a tree expands down to it (`holder.expand`, deliberately not the
  click handler, which toggles), and the row flashes and scrolls into view.
- **Session names** reach tmux as argv (never a shell string), and are gated against
  `list-sessions` on the configured socket, so a client can only reach sessions we listed.
- **Disconnect** kills our attach client only — the tmux session and its processes survive.
  That is the entire point of the product.
- **Service worker** only registers over HTTPS (secure context), so plain http on a LAN
  address works fine but cannot be installed as an offline PWA.

## Where it stands

`python -m pytest -q` is the truth; the count changes most days. Everything asked for so
far is built. The frontend is tested from Python too, by driving a real Chromium over CDP
against a real Argus (`tests/browser/`, above) and reading a measurement back — never by
asserting on a screenshot.

The header fits a phone (it was 424px, so every phone narrower than that was shown the page
shrunk to fit): below 560px it does without the keyboard's shortcuts and the repository (in
Settings → About Argus), and keeps System only while it is an alarm; below 400px its buttons are
42px. `test_layout.py` holds it at 360, 390 and 412px, with the alarm showing too.

Two long-standing gaps, both about the same thing: no TLS, which is what would unlock an
installable PWA, real push notifications and an in-app QR scanner; and no per-device
tokens, so revoking a phone means rotating for everybody.

Kept in mind when touching anything here:

- **`loginctl enable-linger` is not optional** for a `systemd --user` unit. Without it the
  server dies at the last logout, and the report is always "it was working this morning".
- **A board may be watching.** `GET /api/overview` is the one endpoint a watcher token
  opens, so what goes in it is a published interface: adding a field is free, renaming one
  is not.
