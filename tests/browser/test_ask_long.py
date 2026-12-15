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


@pytest.mark.parametrize("size,zoom", [pytest.param(DESKTOP, 1, id="desktop"), pytest.param(DESKTOP, 2, id="desktop-zoomed"),
                                       pytest.param(PHONE, 1, id="phone")])
def test_do_it_is_in_sight_however_long_the_request(make_page, argus, size, zoom):
    said = argus.api("/api/ask", "POST", {"text": LONG, "options": ["Do it", "No"], "session": "agent-long"})
    try:
        page = make_page(viewport=size, route="#/files")
        if zoom != 1:
            page.eval(f"document.documentElement.style.zoom = '{zoom}'; 0")
        page.wait(f"!!{DO_IT}", timeout=15, what="the card")
        page.wait(IN_SIGHT, timeout=5, what="Do it on screen, not under other things")
        # And the words are all there, scrolling inside the card.
        assert page.eval("document.querySelector('.toast.askcard .askwords').scrollHeight > document.querySelector('.toast.askcard .askwords').clientHeight")
    finally:
        argus.api(f"/api/ask/{said['id']}/answer", "POST", {"answer": "No"})
