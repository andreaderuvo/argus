"""A desk's menu → Put away the ones on the right: a browser's "close tabs to the right", except
nothing is closed — they wait in the rail. Pinned desks stay, the way a browser keeps pinned tabs."""

from __future__ import annotations

from .test_flows import eventually


def test_the_desks_on_the_right_go_to_the_rail_and_the_pinned_stay(make_page, argus):
    names = ["Main", "Pinned too", "Three", "Four", "Five"]
    argus.api("/api/prefs", "PATCH", {"changes": {"ws": 4, "wsSeq": 5, "workspaces": [
        {"id": i + 1, "name": n, "desktop": [], **({"pinned": True} if i < 2 else {})} for i, n in enumerate(names)]}})
    page = make_page(route="#/wall?ws=4")
    page.wait("document.querySelectorAll('.wstab[data-ws]').length === 5", timeout=10, what="five desk tabs")
    page.press_until("document.querySelector('.wstab[data-ws=\"1\"] .tabmore')",
                     "!!document.querySelector('dialog.sheet')", "the desk's menu", timeout=5)
    label = "Put away the 3 on the right"
    assert page.eval(f"[...document.querySelectorAll('dialog.sheet button')].some(b => b.textContent === {label!r})")
    page.click_at(*page._center(f"[...document.querySelectorAll('dialog.sheet button')].find(b => b.textContent === {label!r})"))

    page.wait("document.querySelectorAll('.wstab[data-ws]').length === 2", timeout=10, what="two tabs left")
    assert page.eval("[...document.querySelectorAll('#raildesks .railname')].map(e => e.textContent)") == ["Three", "Four", "Five"]

    def saved():
        prefs = argus.api("/api/prefs")["prefs"]
        hidden = {w["name"] for w in prefs["workspaces"] if w.get("hidden")}
        return hidden == {"Three", "Four", "Five"}
    eventually(saved, timeout=10, what="the three put away on the server")
    # The desk on screen was one of them: Main takes over (which desk is on screen is kept per device).
    assert page.eval("document.querySelector('.wstab.on').dataset.ws") == "1"

    # One comes back from the rail with a click, as any desk put away.
    page.click_at(*page._center("[...document.querySelectorAll('#raildesks .raildesk')].find(b => b.textContent.includes('Four'))"))
    page.wait("document.querySelectorAll('.wstab[data-ws]').length === 3", timeout=10, what="Four back in the strip")
