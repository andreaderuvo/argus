"""Dictation and how to get the microphone (static/js/dictate.js, app/certs.py).

"Is there a way on the desktop to turn on the microphone to dictate?" (2026-12-15). Headless Chromium has no
speech service, so a stand-in SpeechRecognition answers with a phrase when started."""

from __future__ import annotations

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
    page.wait("!!document.querySelector('.win[data-session=\"speakwin\"] .winextras .dictate')", timeout=15, what="the 🎤 in the title bar")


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
