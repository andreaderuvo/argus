"""A long request still shows its Do it: the words scroll inside the card, the answers stay in sight
("when the message is long the Do it button is not visible, or maybe when I am zoomed in", 2026-12-15)."""

from __future__ import annotations

import pytest

from .cdp import DESKTOP, PHONE

LONG = "\n\n".join(f"Step {i}: remove the folder results/run-{i} and everything in it, then start again." for i in range(1, 60))
DO_IT = "[...document.querySelectorAll('.toast.askcard button')].find(b => b.textContent === 'Do it')"
IN_SIGHT = (f"(() => {{ const r = {DO_IT}?.getBoundingClientRect(); return !!r && r.height > 0 && r.top >= 0 "
            "&& r.bottom <= innerHeight && r.right <= innerWidth && document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2)"
            f"?.closest('button') === {DO_IT}; }})()")


# The browser's zoom at 200% is a window half as wide and half as tall in CSS pixels, at twice the density —
# what the page sees. (CSS `zoom` on the root was measured differently by WebKit and Chromium.)
ZOOMED = {**DESKTOP, "width": DESKTOP["width"] // 2, "height": DESKTOP["height"] // 2, "deviceScaleFactor": 2}


@pytest.mark.parametrize("size", [pytest.param(DESKTOP, id="desktop"), pytest.param(ZOOMED, id="desktop-zoomed"),
                                  pytest.param(PHONE, id="phone")])
def test_do_it_is_in_sight_however_long_the_request(make_page, argus, size):
    said = argus.api("/api/ask", "POST", {"text": LONG, "options": ["Do it", "No"], "session": "agent-long"})
    try:
        page = make_page(viewport=size, route="#/files")
        page.wait(f"!!{DO_IT}", timeout=15, what="the card")
        page.wait(IN_SIGHT, timeout=5, what="Do it on screen, not under other things")
        # And the words are all there, scrolling inside the card.
        assert page.eval("document.querySelector('.toast.askcard .askwords').scrollHeight > document.querySelector('.toast.askcard .askwords').clientHeight")
    finally:
        argus.api(f"/api/ask/{said['id']}/answer", "POST", {"answer": "No"})


@pytest.mark.parametrize("size", [pytest.param(ZOOMED, id="zoomed"), pytest.param(PHONE, id="phone")])
def test_a_new_version_covers_nothing(make_page, argus, size):
    """2026-12-22: "A new version is ready", a notice over the page, sat on the card's Do it and on the team
    editor's Save (seen in WebKit's CI). Now it is the header's ↻, and a press reloads."""
    said = argus.api("/api/ask", "POST", {"text": LONG, "options": ["Do it", "No"], "session": "agent-long"})
    try:
        page = make_page(viewport=size, route="#/files")
        page.wait(f"!!{DO_IT}", timeout=15, what="the card")
        page.eval("window.__took = 0; import('/js/dialogs.js').then((m) => m.updateBar(() => { window.__took++; })); 0")
        button = "document.getElementById('updatenow')"
        page.wait(f"!!{button} && !{button}.hidden && {button}.getBoundingClientRect().width > 0", what="the header's reload")
        assert page.eval(f"{button}.closest('#bar') !== null && {button}.getBoundingClientRect().right <= innerWidth")
        assert page.eval(f"{button}.title") == "A new version is ready: reload"
        page.wait(IN_SIGHT, timeout=5, what="Do it on screen")
        page.click_at(*page._center(button))
        page.wait("window.__took === 1", what="the press takes the new version")
    finally:
        argus.api(f"/api/ask/{said['id']}/answer", "POST", {"answer": "No"})
