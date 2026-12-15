"""Working or waiting, as the screens show it — with two fake agents in the test's own tmux."""

from __future__ import annotations

import json
import time

import pytest

from .cdp import DESKTOP, PHONE
from .test_flows import eventually

# Named `claude` and `codex` so the server recognises them as agents: one draws like a spinner
# for a while and then goes quiet, the other asks something and waits from the start.
SPINS_THEN_STOPS = """#!/usr/bin/env python3
import sys, time
end = time.time() + {seconds}
while time.time() < end:
    for c in '|/-':
        sys.stdout.write('\\r' + c + ' thinking'); sys.stdout.flush(); time.sleep(0.2)
print('\\ndone. Anything else?'); sys.stdout.flush()
time.sleep(600)
"""
ASKS = """#!/usr/bin/env python3
import time
print('Which do you want: memory or disk?', flush=True)
time.sleep(600)
"""


def agents(tmp_path, argus, spin_for: int):
    (tmp_path / "claude").write_text(SPINS_THEN_STOPS.format(seconds=spin_for))
    (tmp_path / "codex").write_text(ASKS)
    for name in ("claude", "codex"):
        (tmp_path / name).chmod(0o755)
    argus.tmux("new-session", "-d", "-s", "busy", "-x", "80", "-y", "20", str(tmp_path / "claude"))
    argus.tmux("new-session", "-d", "-s", "asking", "-x", "80", "-y", "20", str(tmp_path / "codex"))


def pill(name: str) -> str:
    return f"document.querySelector('.agentstate[data-session={json.dumps(name)}]')"


@pytest.mark.parametrize("size", [pytest.param(DESKTOP, id="desktop"), pytest.param(PHONE, id="phone")])
def test_the_sessions_screen_says_who_is_working_and_who_waits(make_page, argus, tmp_path, size):
    agents(tmp_path, argus, spin_for=14)
    page = make_page(viewport=size, route="#/sessions")
    page.wait(f"{pill('busy')}?.classList.contains('working')", timeout=15, what="busy shown as working")
    page.wait(f"{pill('asking')}?.classList.contains('waiting')", timeout=15, what="asking shown as waiting")
    assert page.eval(f"{pill('asking')}.textContent").startswith("waiting for you")
    # Somebody is waiting: the count turns amber, whether or not anything rang.
    page.wait("[...document.querySelectorAll('.tally, .drawertally, #hamburger')].some(e => e.classList.contains('wants'))",
              timeout=10, what="the amber on the count")
    # And it follows the agent without a reload: the spinner stops, the row changes.
    page.wait(f"{pill('busy')}?.classList.contains('waiting')", timeout=30, what="busy to become waiting once it stops")



def test_the_sessions_screen_shows_which_agent_each_session_runs(make_page, argus, tmp_path):
    """Its icon before the name ("in the list I would like the agents' icons, to tell which agent it is"):
    Claude's for the claude, Codex's for the codex, none for a plain shell."""
    agents(tmp_path, argus, spin_for=2)
    argus.tmux("new-session", "-d", "-s", "plain", "-x", "80", "-y", "20")
    page = make_page(route="#/sessions")
    mark = lambda n: f"document.querySelector('.sessagent[data-session={json.dumps(n)}]')"  # noqa: E731
    page.wait(f"{mark('busy')}?.classList.contains('claude') && !{mark('busy')}.hidden", timeout=15, what="Claude's icon")
    page.wait(f"{mark('asking')}?.classList.contains('codex') && !{mark('asking')}.hidden", timeout=15, what="Codex's icon")
    assert page.eval(f"{mark('busy')}.querySelector('svg') !== null")
    assert page.eval(f"{mark('busy')}.title").startswith("Claude Code")
    # Before the name, on its line.
    assert page.eval(f"{mark('asking')}.nextElementSibling.textContent") == "asking"
    assert page.eval(f"{mark('plain')}.hidden")


def test_the_sessions_list_filters_by_kind_of_agent(make_page, argus, tmp_path):
    """"I must be able to filter the sessions list by kind of agent too": a chip per kind, the shells
    included; pressed it narrows the list, pressed again everything is back, and it is kept."""
    agents(tmp_path, argus, spin_for=2)
    argus.tmux("new-session", "-d", "-s", "plain", "-x", "80", "-y", "20")
    page = make_page(route="#/sessions")
    rows = "[...document.querySelectorAll('.rowwrap.sess .row .name > span:not(.sessagent)')].map(n => n.textContent).sort().join()"
    chip = lambda kind: f"document.querySelector('.sessagents .sessteam[data-agent={json.dumps(kind)}]')"  # noqa: E731
    page.wait(f"{chip('codex')} && {chip('claude')} && {chip('')}", timeout=15, what="a chip per kind")
    page.click(".sessagents .sessteam[data-agent='codex']")
    page.wait(f"{rows} === 'asking'", what="Codex's sessions alone")
    eventually(lambda: argus.api("/api/prefs")["prefs"].get("sessionAgent") == "codex", timeout=10, what="kept")
    page.click(".sessagents .sessteam[data-agent='']")
    page.wait(f"{rows} === 'plain'", what="the shells alone")
    page.click(".sessagents .sessteam[data-agent='']")
    page.wait(f"{rows} === 'asking,busy,plain'", what="everything again")

def test_a_desk_window_shows_the_state_of_its_agent(make_page, argus, tmp_path):
    agents(tmp_path, argus, spin_for=60)
    page = make_page(route="#/sessions")
    page.wait(f"{pill('asking')}?.classList.contains('waiting')", timeout=15, what="the list to know")
    # The row's own button: open this session in a window on a desk.
    page.click_at(*page._center(
        "[...document.querySelectorAll('.rowwrap.sess')].find(w => w.textContent.includes('asking'))"
        ".querySelector('button[title^=\"Open in a window\"]')"))
    page.wait("document.body.classList.contains('wall')", timeout=10, what="the desk")
    page.wait("document.querySelector('.win[data-session=\"asking\"]')?.classList.contains('agent-waiting')",
              timeout=15, what="the window of the waiting agent to say so")
    assert not page.eval("document.querySelector('.win[data-session=\"asking\"]').classList.contains('agent-working')")


def test_the_desk_tabs_say_which_desk_has_an_agent_waiting(make_page, argus, tmp_path):
    """The tab's dot follows the agents' states, not bytes arriving: amber and steady while one
    waits, pulsing while one works — including on a desk not opened since the page loaded,
    which has no windows in the document and is exactly the desk you are not looking at."""
    agents(tmp_path, argus, spin_for=60)
    argus.api("/api/prefs", "PATCH", {"changes": {"ws": 1, "wsSeq": 2, "workspaces": [
        {"id": 1, "name": "Here", "desktop": [{"kind": "term", "name": "busy"}]},
        {"id": 2, "name": "Elsewhere", "desktop": [{"kind": "term", "name": "asking"}]},
    ]}})
    page = make_page(route="#/wall")
    tab = lambda ws: f"document.querySelector('.wstab[data-ws=\"{ws}\"]')"
    page.wait(f"{tab(2)}?.classList.contains('agents-waiting')", timeout=20, what="the unopened desk to say someone waits")
    page.wait(f"{tab(1)}?.classList.contains('agents-working')", timeout=20, what="the open desk to say its agent works")
    assert not page.eval("!!document.querySelector('.deck[data-ws=\"2\"] .win')"), "desk 2 must not have been built"
    assert "waiting for you" in page.eval(f"{tab(2)}.dataset.agents")
    assert not page.eval(f"{tab(1)}.classList.contains('agents-waiting')")
    # Hovering the tab opens a card naming the agent, its session and how long it has waited.
    x, y = page._center(tab(2))
    page.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y, "button": "none"})
    page.wait("document.querySelector('.deskcard')?.isConnected", timeout=5, what="the card under the tab")
    rows = page.eval("JSON.stringify([...document.querySelectorAll('.deskcardrow')].map(r => [r.className, r.textContent]))")
    rows = json.loads(rows)
    assert len(rows) == 1 and "waiting" in rows[0][0] and "asking" in rows[0][1] and "codex" in rows[0][1], rows
    assert page.eval(f"{tab(2)}.title") == "", "the native hint must not open on top of the card"
    import os
    if os.environ.get("ARGUS_SHOT"):           # a picture to look at, never asserted on
        time.sleep(0.5)
        page.screenshot(os.environ["ARGUS_SHOT"])
    page.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": 5, "y": 400, "button": "none"})
    page.wait("!document.querySelector('.deskcard')?.isConnected", timeout=5, what="the card to go")
    assert page.eval(f"{tab(2)}.title") != "", "and the hint comes back"
    # "Got it": seen, nothing to do. The desk stops asking, the amber leaves the counts, and the
    # card says it was seen rather than forgetting the agent.
    x, y = page._center(tab(2))
    page.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y, "button": "none"})
    page.wait("!!document.querySelector('.deskcardok')", timeout=5, what="the Got it button")
    page.click_at(*page._center("document.querySelector('.deskcardok')"))
    page.wait(f"!{tab(2)}.classList.contains('agents-waiting')", timeout=5, what="the desk to stop asking")
    page.wait("![...document.querySelectorAll('.tally, .drawertally, #hamburger')].some(e => e.classList.contains('wants'))",
              timeout=10, what="the amber to leave the counts")  # the next state poll, late on a busy CI
    assert argus.api("/api/tmux/states")["states"]["asking"]["seen"] is True


def test_the_desk_card_opens_over_windows_however_often_they_were_raised(make_page, argus, tmp_path):
    agents(tmp_path, argus, spin_for=60)
    argus.api("/api/prefs", "PATCH", {"changes": {"ws": 1, "wsSeq": 1, "workspaces": [
        {"id": 1, "name": "Here", "desktop": [{"kind": "term", "name": "busy"}, {"kind": "term", "name": "asking"}]},
    ]}})
    page = make_page(route="#/wall")
    page.wait("document.querySelector('.wstab[data-ws=\"1\"]')?.dataset.agents", timeout=20, what="the tab to know its agents")
    # A window raised a thousand times, the way a long day of clicking leaves it.
    page.eval("for (const w of document.querySelectorAll('.win')) w.style.zIndex = 100000")
    x, y = page._center("document.querySelector('.wstab[data-ws=\"1\"]')")
    page.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y, "button": "none"})
    page.wait("!!document.querySelector('.deskcard')", timeout=5, what="the card")
    cx, cy = page._center("document.querySelector('.deskcard .deskcardrow')")
    on_top = page.eval(f"!!document.elementFromPoint({cx}, {cy})?.closest('.deskcard')")
    assert on_top, "the card is drawn over the windows, not behind them"


def test_got_it_all_sets_every_desk_aside_at_once(make_page, argus, tmp_path):
    """After days away, half the desks asking: one press, not one per desk."""
    argus.kill_sessions()                                  # the button counts every agent waiting
    agents(tmp_path, argus, spin_for=2)                    # both end up waiting
    argus.api("/api/prefs", "PATCH", {"changes": {"ws": 1, "wsSeq": 2, "workspaces": [
        {"id": 1, "name": "One", "desktop": [{"kind": "term", "name": "busy"}]},
        {"id": 2, "name": "Two", "desktop": [{"kind": "term", "name": "asking"}]},
    ]}})
    page = make_page(route="#/wall")
    button = "document.querySelector('.deskallseen')"
    page.wait(f"{button} && !{button}.hidden && {button}.textContent.includes('(2)')", timeout=25,
              what="the button, counting both desks")
    # Both waits settled — a wait that begins after the press is a new one, and asks again.
    import time as _t
    def settled():
        st = argus.api("/api/tmux/states")["states"]
        return all(st.get(n, {}).get("state") == "waiting" and _t.time() - st[n]["since"] > 4 for n in ("busy", "asking"))
    from .test_flows import eventually
    eventually(settled, timeout=25, what="both waits to settle")
    page.click_at(*page._center(button))
    page.wait(f"{button}.hidden", timeout=5, what="the button to go once nothing waits")
    states = argus.api("/api/tmux/states")["states"]
    assert states["busy"]["seen"] and states["asking"]["seen"]
    assert not page.eval("!!document.querySelector('.wstab.agents-waiting')"), "no desk asks any more"
