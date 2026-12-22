"""Dictation and how to get the microphone (static/js/dictate.js, app/certs.py).

"Is there a way on the desktop to turn on the microphone to dictate?" (2026-12-15). Headless Chromium has no
speech service, so a stand-in SpeechRecognition answers with a phrase when started."""

from __future__ import annotations

import os
import socket

FAKE_SPEECH = """
window.SpeechRecognition = window.webkitSpeechRecognition = class {
  start() { setTimeout(() => {
    const said = (text, isFinal) => ({ resultIndex: 0, results: [Object.assign([{ transcript: text }], { isFinal })] });
    this.onresult?.(said('hello', false));
    setTimeout(() => { this.onresult?.(said('hello world', true)); this.onend?.(); }, 60);
  }, 30); }
  stop() {}
};
0;
"""


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_the_line_box_takes_what_is_dictated(make_page, argus):
    argus.tmux("new-session", "-d", "-s", "speak", "-x", "80", "-y", "24")
    argus.api("/api/prefs", "PATCH", {"changes": {"composeBar": True}})
    page = make_page(route="#/files")
    page.eval(FAKE_SPEECH)
    page.route("#/term?s=speak")
    page.wait("!!document.querySelector('#compose .dictate') && !document.getElementById('compose').hidden", what="the 🎤 by the line box")
    page.eval("document.querySelector('#compose textarea').value = 'ls'")
    page.click("#compose .dictate")
    page.wait("document.querySelector('#compose textarea').value === 'ls hello world'", what="the phrase after what was typed")
    page.wait("!document.querySelector('#compose .dictate').classList.contains('dictating')", what="the 🎤 off when it ends")


def test_a_terminal_window_gets_a_microphone_where_the_page_can_dictate(make_page, argus):
    argus.tmux("new-session", "-d", "-s", "speakwin", "-x", "80", "-y", "24")
    argus.api("/api/prefs", "PATCH", {"changes": {"ws": 1, "wsSeq": 2, "workspaces": [
        {"id": 1, "name": "Here", "desktop": [{"kind": "term", "name": "speakwin"}]}]}})
    page = make_page(route="#/files")
    page.eval(FAKE_SPEECH)
    page.route("#/wall")
    mic = "document.querySelector('.win[data-session=\"speakwin\"] > .dictate.micfloat')"
    page.wait(f"!!{mic}", timeout=15, what="the round microphone over the terminal")
    # Floating in the window's lower right corner, in sight and on top: never folded under the ⋮.
    assert page.eval(f"""(() => {{ const m = {mic}.getBoundingClientRect(), w = {mic}.closest('.win').getBoundingClientRect();
      return m.width >= 36 && w.right - m.right < 40 && w.bottom - m.bottom < 40
        && document.elementFromPoint(m.left + m.width / 2, m.top + m.height / 2)?.closest('.dictate') === {mic}; }})()""")
    if path := os.environ.get("ARGUS_SHOT"):
        page.screenshot(path)


def test_settings_say_whether_the_microphone_works_and_how(make_page):
    page = make_page(route="#/files")
    page.route("#/settings?at=securemic")
    page.wait("!!document.querySelector('#securemic .backupline')", what="the section")
    # Loopback is a secure context: it says so.
    assert page.eval("document.querySelector('#securemic .backupline').classList.contains('good')")
    # Plain http to a network address is not: the guide for this browser, with what to paste.
    page.eval("Object.defineProperty(window, 'isSecureContext', { value: false, configurable: true }); 0")
    page.route("#/files")
    page.route("#/settings?at=securemic")
    page.wait("!!document.querySelector('#securemic .backupline.off')", what="the warning")
    codes = page.eval("[...document.querySelectorAll('#securemic .micguide code')].map(c => c.textContent)")
    assert "chrome://flags/#unsafely-treat-insecure-origin-as-secure" in codes
    assert page.eval("location.origin") in codes
    assert any(c.startswith("edge://flags/") for c in codes), "the other browsers, folded"


def test_https_is_turned_on_from_settings_and_offers_the_certificate(make_page, argus):
    port = free_port()
    page = make_page(route="#/settings?at=securemic")
    page.wait("!!document.getElementById('httpson')", what="the switch")
    page.settle()            # Settings' other sections arrive late and move the switch (WebKit's CI clicked beside it)
    page.eval(f"document.getElementById('httpsport').value = '{port}'")
    page.click("#httpson")
    page.wait("!!document.querySelector('#securemic .micca')", timeout=30, what="the certificate to download")
    shown = page.eval("document.querySelector('#securemic .michttps').textContent")
    assert f":{port}/" in shown and "SHA-256" in shown
    said = argus.api("/api/https")
    assert said["running"] and said["port"] == port
    page.click("#httpson")
    page.wait("!document.querySelector('#securemic .micca') && !!document.getElementById('httpson')", timeout=20, what="off again")
    assert not argus.api("/api/https")["running"]


HELD_SPEECH = """
window.SpeechRecognition = window.webkitSpeechRecognition = class {
  start() { window.__listening = true; setTimeout(() => this.onresult?.({ resultIndex: 0,
    results: [Object.assign([{ transcript: 'held' }], { isFinal: false })] }), 30); }
  stop() { window.__listening = false; setTimeout(() => {
    this.onresult?.({ resultIndex: 0, results: [Object.assign([{ transcript: 'held words' }], { isFinal: true })] });
    this.onend?.(); }, 20); }
};
0;
"""


def test_held_down_it_listens_and_letting_go_writes(make_page, argus):
    """Like a voice message: hold, talk, let go ("press and release", 2026-12-15)."""
    argus.tmux("new-session", "-d", "-s", "hold", "-x", "80", "-y", "24")
    argus.api("/api/prefs", "PATCH", {"changes": {"composeBar": True}})
    page = make_page(route="#/files")
    page.eval(HELD_SPEECH)
    page.route("#/term?s=hold")
    page.wait("!!document.querySelector('#compose .dictate') && !document.getElementById('compose').hidden", what="the microphone")
    x, y = page._center("document.querySelector('#compose .dictate')")
    page.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y, "button": "none"})
    page.send("Input.dispatchMouseEvent", {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1})
    page.wait("window.__listening === true && document.querySelector('#compose .dictate').classList.contains('dictating')",
              what="listening while held")
    page.eval("new Promise(r => setTimeout(r, 600))")
    assert page.eval("window.__listening === true"), "still listening while held"
    page.send("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1})
    page.wait("window.__listening === false", what="let go: it stops")
    page.wait("document.querySelector('#compose textarea').value.trim() === 'held words'", what="and what was said is written")
    # A short tap starts it and leaves it on; a second tap stops it.
    page.click("#compose .dictate")
    page.wait("window.__listening === true", what="a tap starts it")
    page.eval("new Promise(r => setTimeout(r, 500))")
    assert page.eval("window.__listening === true"), "a tap leaves it on"
    page.click("#compose .dictate")
    page.wait("window.__listening === false", what="a second tap stops it")


def test_the_spoken_language_is_chosen_apart_from_the_menus(make_page, argus):
    """Menus in English, speech in Italian: recognition set to the menus' language heard nothing (2026-12-15)."""
    argus.tmux("new-session", "-d", "-s", "spoken", "-x", "80", "-y", "24")
    argus.api("/api/prefs", "PATCH", {"changes": {"composeBar": True, "lang": "en"}})
    page = make_page(route="#/files")
    page.eval("""window.SpeechRecognition = window.webkitSpeechRecognition = class {
      start() { window.__lang = this.lang; setTimeout(() => this.onend?.(), 10); } stop() {} }; 0""")
    page.route("#/settings?at=securemic")
    page.wait("!!document.getElementById('speechlang')", what="the spoken language")
    page.eval("const s = document.getElementById('speechlang'); s.value = 'it-IT'; s.dispatchEvent(new Event('change')); 0")
    page.route("#/term?s=spoken")
    page.wait("!!document.querySelector('#compose .dictate') && !document.getElementById('compose').hidden", what="a microphone")
    page.click("#compose .dictate")
    page.wait("window.__lang === 'it-IT'", what="recognition in Italian")
