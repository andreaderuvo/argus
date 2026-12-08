"""The header's bell silences Argus: a bell rung meanwhile makes no toast (nor sound, nor
notification) and the server signs it `silent`; pressed again, Argus rings again."""

from __future__ import annotations

from .test_flows import eventually

TOAST = "[...document.querySelectorAll('.toast:not(.askcard)')].some(t => t.textContent.includes({name!r}))"


def test_the_bell_in_the_header_silences_argus_and_brings_it_back(make_page, argus):
    page = make_page(route="#/files")
    page.wait("!!document.querySelector('#hush svg')", timeout=10, what="the silence button")
    assert not page.eval("document.querySelector('#hush').classList.contains('on')")

    page.click_at(*page._center("document.querySelector('#hush')"))
    page.wait("document.querySelector('#hush').classList.contains('on')", timeout=5, what="silenced")
    assert page.eval("document.querySelector('#hush').getAttribute('aria-pressed')") == "true"
    eventually(lambda: argus.api("/api/prefs")["prefs"].get("silent") is True, timeout=10, what="silent on the server")

    bell = argus.api("/api/bell", "POST", {"session": "quiet-one", "why": "done", "text": "finished quietly"})
    assert bell.get("silent") is True, bell
    page.wait("document.querySelector('#hush').classList.contains('on')", timeout=2)
    # The bell is kept (the stream delivered it) without a toast for it.
    page.eval("new Promise(r => setTimeout(r, 2500))")
    assert not page.eval(TOAST.format(name="quiet-one"))

    page.click_at(*page._center("document.querySelector('#hush')"))
    page.wait("!document.querySelector('#hush').classList.contains('on')", timeout=5, what="ringing again")
    eventually(lambda: "silent" not in argus.api("/api/prefs")["prefs"], timeout=10, what="silent gone from the server")
    bell = argus.api("/api/bell", "POST", {"session": "loud-one", "why": "done", "text": "finished out loud"})
    assert not bell.get("silent")
    page.wait(TOAST.format(name="loud-one"), timeout=15, what="the next bell's toast")
