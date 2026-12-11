"""The Bookmarks screen: kept by hand, kept from the machine (an agent) and shown at once, changed
in place, forgotten."""

from __future__ import annotations

from .test_flows import eventually

ROWS = "[...document.querySelectorAll('.bmrow')].map(r => r.textContent)"


def forget_all(argus):
    for one in argus.api("/api/bookmarks")["items"]:
        argus.api(f"/api/bookmarks/{one['id']}", "DELETE")


def test_bookmarks_kept_by_hand_and_by_an_agent_changed_and_forgotten(make_page, argus):
    forget_all(argus)
    page = make_page(route="#/bookmarks")
    page.wait("!!document.querySelector('.bookmarks .bmadd')", timeout=10, what="the bookmarks screen")
    page.wait("document.querySelector('.bmlist').textContent.includes('No bookmarks yet')", timeout=5)

    # By hand: the address, a name, what it is — Enter keeps it.
    page.click(".bmadd .bmurl")
    page.type("example.com/dashboard")
    page.click(".bmadd .bmtitle")
    page.type("Run dashboard")
    page.click(".bmadd .bmnote")
    page.type("the live plots of run 7")
    page.key("Enter")
    page.wait("document.querySelectorAll('.bmrow').length === 1", timeout=5, what="the bookmark kept")
    kept = argus.api("/api/bookmarks")["items"]
    assert [(x["url"], x["title"], x["note"]) for x in kept] == [("https://example.com/dashboard", "Run dashboard", "the live plots of run 7")]
    assert page.eval("document.querySelector('.bmrow .bmhost').textContent") == "example.com"

    # From the machine — an agent's bookmark_add — and the screen shows it without a reload.
    argus.api("/api/bookmarks", "POST", {"url": "https://example.org/paper", "title": "The paper", "note": "accepted version"})
    page.wait("document.querySelectorAll('.bmrow').length === 2", timeout=10, what="the agent's bookmark, shown at once")
    assert "The paper" in page.eval(ROWS)[0], "newest first"

    # The filter.
    page.click(".bmbar .jfind")
    page.type("plots")
    page.wait("document.querySelectorAll('.bmrow').length === 1", timeout=5, what="filtered")
    assert "Run dashboard" in page.eval(ROWS)[0]
    page.eval("(() => { const f = document.querySelector('.bmbar .jfind'); f.value = ''; f.dispatchEvent(new Event('input')); })()")
    page.wait("document.querySelectorAll('.bmrow').length === 2", timeout=5)

    # Changed in place.
    page.click(".bmrow:nth-child(1) .bmacts button:nth-child(2)")
    page.wait("!!document.querySelector('.bmrow.editing textarea')", timeout=5, what="the edit form")
    page.eval("(() => { const d = document.querySelector('.bmrow.editing textarea'); d.value = 'the version in print'; })()")
    page.click_text("Save", within=".bmrow.editing button")
    eventually(lambda: argus.api("/api/bookmarks")["items"][0]["note"] == "the version in print", timeout=10, what="saved")
    page.wait("[...document.querySelectorAll('.bmdesc')].some(d => d.textContent === 'the version in print')", timeout=5)

    # Forgotten.
    page.click(".bmrow:nth-child(1) .bmacts button:nth-child(3)")
    page.wait("document.querySelectorAll('.bmrow').length === 1", timeout=5, what="forgotten")
    assert [x["title"] for x in argus.api("/api/bookmarks")["items"]] == ["Run dashboard"]
    forget_all(argus)
