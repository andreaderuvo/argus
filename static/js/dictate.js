/* Dictation, and how to get the microphone at all.
 *
 * "Is there a way on the desktop to turn on the microphone to dictate?" (2026-12-15). The browser turns speech
 * into text itself (the Web Speech API: Chrome, Edge, Safari, argus-bridge's window), but only for a page in a
 * secure context — https, or localhost. Argus is usually plain http to a network address, so the microphone is
 * refused before anyone is asked. Two ways out, both explained in Settings → Microphone and https:
 *   - a Chromium browser can be told this one address counts as secure (its flags page; a page cannot open
 *     chrome:// itself, so the guide copies what to paste);
 *   - Argus can serve https too, with an authority of its own installed once on each device (app/certs.py).
 * The system's own dictation (Fn Fn on a Mac, Win+H on Windows, the keyboard's microphone on a phone) needs
 * none of this and is said first.
 */
// <imports> generated from what this file uses; edit the code, not this list
import { savePrefs } from '/js/core.js';
import { copyText, toast } from '/js/dialogs.js';
import { el } from '/js/dom.js';
import { icon } from '/js/icons.js';
import { getJSON, postJSON } from '/js/reconnect.js';
import { go } from '/js/router.js';
import { prefs, token } from '/js/state.js';
import { preferredLanguage, t } from '/js/words.js';
// </imports>

const Recognition = () => window.SpeechRecognition || window.webkitSpeechRecognition || null;

/** This page can turn speech into text now. */
export function canDictate() {
  return !!(window.isSecureContext && Recognition());
}

const SPEECH = { it: 'it-IT', en: 'en-US', es: 'es-ES', fr: 'fr-FR' };

/* The language spoken is not the language of the menus: someone reading Argus in English may well talk
 * Italian, and recognition set to English heard Italian as nothing (2026-12-15). So: the one chosen in
 * Settings, else the browser's own language, else the page's. */
const SPOKEN = [['it-IT', 'Italiano'], ['en-US', 'English (US)'], ['en-GB', 'English (UK)'], ['es-ES', 'Español'],
  ['fr-FR', 'Français'], ['de-DE', 'Deutsch'], ['pt-PT', 'Português']];

function speechLanguage() {
  return prefs.speechLang || navigator.language || SPEECH[preferredLanguage(Object.keys(SPEECH))] || 'en-US';
}

function spokenRow() {
  const pick = el('select', { id: 'speechlang', className: 'speechlang' }, [
    el('option', { value: '', textContent: t('as the browser: {lang}', { lang: navigator.language || '?' }) }),
    ...SPOKEN.map(([code, name]) => el('option', { value: code, textContent: name }))]);
  pick.value = prefs.speechLang || '';
  pick.onchange = () => { prefs.speechLang = pick.value || undefined; if (!pick.value) delete prefs.speechLang; savePrefs(); };
  return el('label', { className: 'micspoken' }, [el('span', { textContent: t('The language you speak') }), pick]);
}

let listening = null;           // { rec, button } while one microphone is open: one at a time

function stopListening() {
  if (!listening) return;
  const { rec, button, bubble } = listening;
  listening = null;
  try { rec.stop(); } catch { /* already stopped */ }
  button.classList.remove('dictating');
  button.setAttribute('aria-pressed', 'false');
  bubble?.remove();
}

/** A 🎤 button. Pressed: listens, `onInterim(text)` while words are being made out, `onText(text)` for each
 *  finished phrase; pressed again (or Escape, or silence) it stops. Where the page cannot dictate it explains
 *  why and offers the guide instead of doing nothing. */
const TALK_HOLD = 400;                       // ms: held longer than this, letting go stops

export function dictateButton({ onText, onInterim = null, cls = '', bubble = false } = {}) {
  const button = el('button', { type: 'button', className: `dictate ${cls}`.trim(), title: t('Dictate: hold and talk, or tap to start and tap to stop') }, icon('mic'));
  button.setAttribute('aria-pressed', 'false');
  // Two ways, like a voice message: hold it and talk, let go and it is written; or tap it once to start
  // and once more to stop ("I like something like WhatsApp, press and release", 2026-12-15).
  let downAt = 0;
  button.addEventListener('pointerdown', (e) => {
    e.stopPropagation();
    if (e.button !== 0) return;
    e.preventDefault();
    if (listening?.button === button) { downAt = 0; stopListening(); return; }
    downAt = performance.now();
    try { button.setPointerCapture(e.pointerId); } catch { /* gone */ }
    start();
  });
  const release = () => {
    if (downAt && performance.now() - downAt > TALK_HOLD && listening?.button === button) stopListening();
    downAt = 0;
  };
  button.addEventListener('pointerup', release);
  button.addEventListener('pointercancel', release);
  button.addEventListener('contextmenu', (e) => e.preventDefault());
  button.onclick = (e) => {
    e.preventDefault();
    e.stopPropagation();
    if (e.detail !== 0) return;              // a pointer: handled on press and release
    if (listening?.button === button) { stopListening(); return; }
    start();
  };
  const start = () => {
    stopListening();
    if (!canDictate()) {
      toast(window.isSecureContext
        ? t('This browser cannot turn speech into text: use your system’s dictation (Fn twice on a Mac, Win+H on Windows).')
        : t('The microphone needs https on this address — tap to see how'), !window.isSecureContext,
      () => go('#/settings?at=securemic'));
      return;
    }
    const Rec = Recognition();
    const rec = new Rec();
    rec.lang = speechLanguage();
    rec.continuous = true;
    rec.interimResults = true;
    const shown = bubble ? el('div', { className: 'dictatebubble' }) : null;
    if (shown) {
      const box = button.getBoundingClientRect();
      shown.style.left = `${Math.max(8, Math.min(box.left, window.innerWidth - 320))}px`;
      shown.style.top = `${box.bottom + 6}px`;
      shown.textContent = t('Listening…');
      document.body.append(shown);
    }
    rec.onresult = (ev) => {
      let interim = '';
      for (let i = ev.resultIndex; i < ev.results.length; i++) {
        const r = ev.results[i];
        if (r.isFinal) onText(r[0].transcript.trim());
        else interim += r[0].transcript;
      }
      onInterim?.(interim);
      if (shown) shown.textContent = interim || t('Listening…');
    };
    rec.onerror = (ev) => {
      if (ev.error === 'not-allowed' || ev.error === 'service-not-allowed') {
        toast(t('The microphone was refused: allow it for this address in the browser (the icon beside the address)'), true);
      } else if (ev.error === 'network') {
        toast(t('The browser’s speech service could not be reached'), true);
      } else if (ev.error === 'no-speech' || ev.error === 'audio-capture') {
        // Silence where there should be a voice: on a Mac, nearly always the system not lending the microphone
        // to the browser — the page is allowed, the browser gets nothing, and nothing said so (2026-12-15).
        toast(t('Nothing was heard: check the system lets the browser use the microphone (on a Mac: System Settings → Privacy & Security → Microphone), and which microphone is chosen'), true);
      } else if (ev.error !== 'aborted') {
        toast(t('Dictation stopped: {why}', { why: ev.error }), true);
      }
    };
    rec.onend = () => { if (listening?.rec === rec) stopListening(); onInterim?.(''); };
    listening = { rec, button, bubble: shown };
    button.classList.add('dictating');
    button.setAttribute('aria-pressed', 'true');
    try { rec.start(); } catch (err) { stopListening(); toast(err.message, true); }
  };
  return button;
}

document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && listening) stopListening(); }, true);

// ------------------------------------------------------------------------------------------ Settings

function whichBrowser() {
  const ua = navigator.userAgent;
  if (/iPhone|iPad/.test(ua) || (/Macintosh/.test(ua) && navigator.maxTouchPoints > 1)) return 'ios';
  if (/Firefox\//.test(ua)) return 'firefox';
  if (/Edg\//.test(ua)) return 'edge';
  if (/OPR\//.test(ua)) return 'opera';
  if (/Vivaldi/.test(ua)) return 'vivaldi';
  if (navigator.brave) return 'brave';
  if (/Chrome\//.test(ua)) return 'chrome';
  if (/Safari\//.test(ua)) return 'safari';
  if (/AppleWebKit/.test(ua)) return 'bridge';        // argus-bridge's window: WebKit, no "Safari" in its name
  return 'other';
}

function whichSystem() {
  const ua = navigator.userAgent;
  if (/iPhone|iPad/.test(ua) || (/Macintosh/.test(ua) && navigator.maxTouchPoints > 1)) return 'ios';
  if (/Android/.test(ua)) return 'android';
  if (/Macintosh|Mac OS X/.test(ua)) return 'mac';
  if (/Windows/.test(ua)) return 'windows';
  return 'linux';
}

const CHROMIUM = { chrome: ['Chrome', 'chrome'], edge: ['Edge', 'edge'], brave: ['Brave', 'brave'], opera: ['Opera', 'opera'], vivaldi: ['Vivaldi', 'vivaldi'] };
const FLAG = 'flags/#unsafely-treat-insecure-origin-as-secure';

function copyRow(label, text) {
  const b = el('button', { type: 'button', className: 'ghost inline' }, [icon('copy'), el('span', { textContent: t('Copy') })]);
  b.onclick = async () => { if (await copyText(text)) toast(t('copied')); };
  return el('div', { className: 'micstep' }, [el('span', { className: 'grow' }, [
    el('span', { className: 'meta', textContent: label }), el('code', { textContent: text })]), b]);
}

function steps(lines) {
  return el('ol', { className: 'micsteps' }, lines.map((l) => el('li', {}, Array.isArray(l) ? l : [l])));
}

function chromiumGuide(kind) {
  const [name, scheme] = CHROMIUM[kind];
  return el('div', { className: 'micguide' }, [
    el('p', { textContent: t('{browser}: let this one address use the microphone (a minute, nothing to install).', { browser: name }) }),
    steps([
      [el('span', { textContent: t('Open a new tab and paste this in the address bar (a page cannot open it for you):') }),
        copyRow(t('the settings page'), `${scheme}://${FLAG}`)],
      [el('span', { textContent: t('In the box of “Insecure origins treated as secure”, paste:') }),
        copyRow(t('this Argus'), location.origin)],
      t('Set it to Enabled, then press Relaunch at the bottom. Come back here: the microphone button works.'),
    ]),
  ]);
}

function systemDictation() {
  const os = whichSystem();
  const said = {
    mac: t('On a Mac: press Fn (🌐) twice, or the shortcut in System Settings → Keyboard → Dictation.'),
    windows: t('On Windows: press Win+H.'),
    ios: t('On an iPhone or iPad: the microphone on the keyboard.'),
    android: t('On Android: the microphone on the keyboard.'),
    linux: t('On Linux: whatever dictation your desktop offers.'),
  }[os];
  return el('p', { className: 'meta', textContent: `${t('Always works, with nothing to set up: your system’s own dictation writes wherever the cursor is.')} ${said}` });
}

const INSTALL = {
  mac: () => steps([
    t('Download the certificate below and open it: Keychain Access asks where to put it — choose “login”.'),
    t('In Keychain Access, double-click “Argus local authority”, open Trust and set “When using this certificate” to Always Trust. Close it and type your password.'),
    t('Chrome, Safari and argus-bridge’s window now trust the https address (restart Chrome if it was open).'),
    // Keychain Access answers -25294 when its import lands on a keychain it cannot write (2026-12-15): the
    // command line puts it in the login keychain and trusts it in one step, asking for the password once.
    [t('If Keychain Access says “error -25294”, do it from Terminal instead (it asks for your password):'),
      copyRow(t('in Terminal'), 'security add-trusted-cert -r trustRoot -k ~/Library/Keychains/login.keychain-db ~/Downloads/argus-ca.crt')],
  ]),
  ios: () => steps([
    t('Open this page in Safari and download the certificate below; allow the download.'),
    t('Settings → Profile Downloaded → Install.'),
    t('Then Settings → General → About → Certificate Trust Settings: turn on “Argus local authority”.'),
  ]),
  android: () => steps([
    t('Download the certificate below.'),
    t('Settings → Security → Encryption & credentials → Install a certificate → CA certificate, and pick it.'),
  ]),
  windows: () => steps([
    t('Download the certificate below and open it: Install Certificate…'),
    t('Current user → Place all certificates in the following store → Trusted Root Certification Authorities → Finish.'),
    t('Restart the browser.'),
  ]),
  linux: () => steps([
    t('Download the certificate below.'),
    t('Chrome: Settings → Privacy and security → Security → Manage certificates → Authorities → Import, tick “Trust this certificate for identifying websites”.'),
  ]),
};
const SYSTEM_NAME = { mac: 'Mac', ios: 'iPhone / iPad', android: 'Android', windows: 'Windows', linux: 'Linux' };

export function secureMicRows() {
  const box = el('div', { className: 'securemic', id: 'securemic' });
  const kind = whichBrowser();
  const os = whichSystem();
  const head = window.isSecureContext
    ? el('p', { className: 'backupline good' }, [icon('tick'), el('span', { textContent: Recognition()
      ? t('This page may use the microphone: dictate with the microphone button beside the line box and on a terminal’s title bar.')
      : t('This page may use the microphone, but this browser cannot turn speech into text.') })])
    : el('p', { className: 'backupline off' }, [icon('warn'), el('span', { textContent:
      t('This page cannot use the microphone: it is plain http to a network address, and browsers allow the microphone only over https.') })]);
  box.append(head, ...(Recognition() ? [spokenRow()] : []), systemDictation());

  if (!window.isSecureContext) {
    if (CHROMIUM[kind]) box.append(chromiumGuide(kind));
    else if (kind === 'firefox') box.append(el('p', { className: 'meta', textContent: t('Firefox cannot turn speech into text: use your system’s dictation, or Chrome.') }));
    else box.append(el('p', { className: 'meta', textContent: t('This browser has no switch for it: use the https address below.') }));
    const others = Object.keys(CHROMIUM).filter((k) => k !== kind);
    box.append(el('details', { className: 'micothers' }, [
      el('summary', { textContent: t('In another browser') }),
      ...others.map((k) => chromiumGuide(k)),
      el('p', { className: 'meta', textContent: t('Safari, iPhone, iPad and argus-bridge’s window have no such switch: they need the https address.') }),
    ]));
  }

  const https = el('div', { className: 'michttps' });
  box.append(el('h3', { className: 'settingsub', textContent: t('The https address') }), https);
  const paint = async () => {
    let s;
    try { s = await getJSON('/api/https'); } catch (e) { https.replaceChildren(el('p', { className: 'meta bad', textContent: e.message })); return; }
    if (s.main_tls) {
      https.replaceChildren(el('p', { className: 'meta', textContent: t('This Argus is already served over https.') }));
      return;
    }
    const on = s.on && s.running;
    // The switch is a button of its own and the port a field beside it: a field inside a button is not
    // HTML, and WebKit (Safari) neither let the port be typed nor took the press.
    const state = el('button', { type: 'button', className: `sw${on ? ' on' : ''}`, id: 'httpson', textContent: on ? t('ON') : t('OFF'), ariaPressed: String(on), title: t('Also on https') });
    const port = el('input', { type: 'number', className: 'linkbox httpsport', value: s.port || 8443, min: 1, max: 65535, id: 'httpsport', ariaLabel: t('Port') });
    port.addEventListener('click', (e) => e.stopPropagation());
    const row = el('div', { className: 'row setting' }, [
      el('span', { className: 'grow' }, [el('span', { className: 'name', textContent: t('Also on https') }),
        el('span', { className: 'meta', textContent: t('a second address, beside this one, with a certificate of your own — this address keeps working') })]),
      el('span', { className: 'meta', textContent: t('Port') }), port, state]);
    row.onclick = async () => {
      if (state.disabled) return;
      state.disabled = true;
      state.textContent = '…';
      try { await postJSON('/api/https', { on: !on, port: Number(port.value) || 8443 }); } catch (e) { toast(e.message, true); }
      paint();
    };
    const rows = [row];
    if (s.on && s.running) {
      const there = `https://${location.hostname}:${s.port}/`;
      const known = (s.names || []).includes(location.hostname);
      const open = el('button', { type: 'button', className: 'primary inline', textContent: t('Open the https address') });
      open.onclick = () => window.open(`${there}#token=${encodeURIComponent(token)}`, '_blank', 'noopener');
      const ca = el('button', { type: 'button', className: 'ghost inline micca' }, [icon('download'), el('span', { textContent: t('Download the certificate') })]);
      ca.onclick = () => { const a = el('a', { href: '/argus-ca.crt', download: 'argus-ca.crt' }); document.body.append(a); a.click(); a.remove(); };
      rows.push(copyRow(t('the https address'), there));
      if (!known) rows.push(el('p', { className: 'meta bad', textContent: t('The certificate does not name {host}: reach Argus by one of {names}.', { host: location.hostname, names: (s.names || []).join(', ') }) }));
      rows.push(el('p', { className: 'meta', textContent: t('Install the certificate once on each device ({system} here), then open the https address:', { system: SYSTEM_NAME[os] }) }),
        INSTALL[os](),
        el('div', { className: 'micacts' }, [ca, open]),
        el('details', { className: 'micothers' }, [el('summary', { textContent: t('On another device') }),
          ...Object.keys(INSTALL).filter((k) => k !== os).flatMap((k) => [el('h4', { textContent: SYSTEM_NAME[k] }), INSTALL[k]()])]),
        el('p', { className: 'meta micfp', textContent: t('To check the file you installed is this one: SHA-256 {fp}', { fp: s.fingerprint || '' }) }),
        el('p', { className: 'meta', textContent: t('Its private key never leaves this machine. The http address keeps working; argus-bridge keeps the address it was given.') }));
    }
    https.replaceChildren(...rows);
  };
  paint();
  return box;
}
