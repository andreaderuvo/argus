"""An agent key: what it opens, and — mostly — what it does not.

The point of this scope is subtraction, so the tests that matter are the refusals. An agent
living in a session on this machine can read the config file anyway; what this decides is the
shape of the access it takes when it does, and that is only true for as long as the list stays
short. A route added to `AGENT_ROUTES` without a reason should make one of these fail.
"""

from __future__ import annotations

import shutil
import pytest
from fastapi.testclient import TestClient

from app.auth import AGENT_ROUTES

AGENT_TOKEN = "a" * 64


@pytest.fixture
def app_with_agent(tmp_path, monkeypatch):
    from app.config import Config
    from app.main import create_app

    cfg = Config(token="m" * 64, roots=[tmp_path], listen="127.0.0.1:0")
    cfg.agents = [{"name": "in-session", "token": AGENT_TOKEN}]
    cfg.allow_write = True
    return create_app(cfg)


@pytest.fixture
def agent(app_with_agent):
    client = TestClient(app_with_agent)
    client.headers.update({"authorization": f"Bearer {AGENT_TOKEN}"})
    return client


@pytest.mark.skipif(not shutil.which("tmux"), reason="needs tmux")
def test_it_may_ask_what_is_happening(agent):
    assert agent.get("/api/who").status_code == 200
    assert agent.get("/api/tmux/sessions").status_code == 200
    assert agent.get("/api/launchers").status_code == 200


def test_it_may_ring(agent):
    assert agent.post("/api/bell", json={"why": "asking", "text": "stuck"}).status_code == 200


@pytest.mark.parametrize("method, path, body", [
    ("GET", "/api/file?path=/etc/passwd", None),
    ("GET", "/api/list?path=/", None),
    ("POST", "/api/tmux/kill", {"name": "anything"}),
    ("POST", "/api/tmux/new", {"name": "anything"}),
    ("POST", "/api/ports", {"port": 8000, "open": True}),
    ("POST", "/api/devices", {"name": "a new key for me"}),
    ("DELETE", "/api/devices/whatever", None),
    ("POST", "/api/journal", {"older_than": 0}),
    ("POST", "/api/shutdown", None),
    # Adding one is allowed; removing one deletes work, so it is not.
    ("DELETE", "/api/git/worktree?path=/tmp", None),
    ("POST", "/api/fs/delete", {"path": "/tmp/x"}),
])
def test_the_things_it_must_never_do(agent, method, path, body):
    """Files, killing, ports, tokens, the journal, the server itself.

    Every one of these is something the master token can do and an agent has no business
    doing to hand work to another agent — which is the whole argument for a second scope
    rather than sharing the key.
    """
    answer = agent.request(method, path, json=body)
    assert answer.status_code == 403, f"{method} {path} answered {answer.status_code}"
    # And it says what it *may* do, because a 403 with no way forward is how people end up
    # using the master token instead.
    assert "agent key may only" in answer.text


def test_the_refusal_names_the_routes_it_has(agent):
    answer = agent.post("/api/tmux/kill", json={"name": "x"})
    for said in ("/api/who", "/api/bell", "/api/relay", "/api/tmux/launch"):
        assert said in answer.text


def test_no_websocket_for_an_agent(agent):
    """The terminal is a WebSocket, and one of those is the ability to type anywhere.

    This is the single most important line in the scope: everything else it may do is bounded
    by a route, and a terminal is bounded by nothing.
    """
    with pytest.raises(Exception):
        with agent.websocket_connect(f"/ws/term?session=x&token={AGENT_TOKEN}"):
            pass


def test_a_wrong_token_is_not_an_agent(app_with_agent):
    client = TestClient(app_with_agent)
    client.headers.update({"authorization": "Bearer " + "z" * 64})
    assert client.get("/api/who").status_code == 401


def test_the_master_key_still_does_everything(app_with_agent):
    client = TestClient(app_with_agent)
    client.headers.update({"authorization": "Bearer " + "m" * 64})
    assert client.get("/api/who").status_code == 200
    assert client.get("/api/journal").status_code == 200


def test_the_list_of_what_an_agent_may_do_is_short():
    """A guard on the guard.

    The value of this scope is that it is small enough to hold in your head. If it grows, that
    should be a decision somebody makes on purpose, with this test in front of them.

    It has grown twice. Twelve to fourteen, for `GET` and `POST /api/runs`: those reach a
    noticeboard held in memory that says which orchestration is running and how far it has
    got. Posting to it cannot start, stop or reach an agent, cannot touch a file, and changes
    nothing if no browser is open. It buys the ability to *watch* an agent-driven
    orchestration, which is the opposite of a widening — one you can see is one you can stop.

    Fourteen to fifteen, for `POST /api/ask`: an agent putting a question in front of a person
    and waiting for the reply. It is the narrowest kind of power there is, because what it
    buys is *less* autonomy: the agent stops and defers. And the matching half is deliberately
    absent — `POST /api/ask/<id>/answer` is not reachable with this key and is not meant to be,
    since the entire value of a question is that a person answered it. `GET /api/ask/<id>` is
    reached by prefix rather than by name, the id being in the path; that rule is GET-only,
    which is what keeps answering out.

    Fifteen to sixteen, for `GET /api/teams` (2026-10-06): an agent in a team reading the round,
    whose turn it is and what the last check said. Read only — `POST /api/teams` and go / pause /
    stop stay out, and the test below checks it.

    Sixteen to seventeen, for `POST /api/desks` (2026-10-06): an agent asked "open a desk called
    pippo with a Codex and a Claude in it" makes the empty desk (or finds it) and shows it, and
    renames one when asked. Nothing reachable with this key removes a desk or what is in it.

    Seventeen to nineteen, for `GET` and `POST /api/todo` (2026-10-06), plus `PATCH
    /api/todo/<id or #n>` by prefix: "work on to-do #1 and mark it done when you have". Reading the
    list, adding to it and moving one along; removing one stays with the person.

    Nineteen to twenty-two, for `GET /api/teams/task`, `POST /api/teams/done` and `GET
    /api/teams/expecting` (2026-10-07): an agent in a team reads its task, reports its turn and is
    asked by its Stop guard whether it has — the structured channel that replaced appending a
    block to a markdown file. Starting, stopping or editing a team stays with the person.

    Twenty-two to twenty-four the same day, for `POST /api/teams/check` and `POST
    /api/teams/propose`: an agent asked to design a team checks what it wrote and leaves it in the
    project as team.yaml, with a bell. Starting it is still the person's.

    Twenty-four to twenty-six, for `GET /api/agent/actions` and `POST /api/agent/request` (and
    GET of one's own request by prefix): anything else on a fixed list — start a team in a desk,
    end a session… — *requested*, put to the person as Do it / No, and done by Argus with the full
    key only on their tap (app/consent.py). The key itself still does none of it.

    Twenty-eight to thirty-five on 2026-10-17, for the notes (app/notes.py): list, read, make, add
    to, write, rename and delete — Argus's own folder of plain files, a delete kept in its .trash.
    Nothing outside that folder is reached.

    Thirty-six on 2026-11-04: `GET /api/needs`, read only — what already waits on the person, so a
    lead agent sees it before adding to it.

    Thirty-seven on 2026-11-05: `GET /api/computers`, the computers connected through argus-bridge and
    the address of the browser each lends (app/computers.py) — what an agent is lent it for.

    Thirty-eight on 2026-11-10: `POST /api/computers/login`, an agent signed in with the person's saved
    login in its own tab. The password never reaches this server: argus-bridge types it on the person's
    computer, after asking the person there, and only on the login's own site.

    Forty on 2026-12-11: `GET` and `POST /api/bookmarks` — "put it in the bookmarks with a short
    description" (app/bookmarks.py); changing one is PATCH by prefix, forgetting one a request.
    """
    assert len(AGENT_ROUTES) <= 40
    assert ("POST", "/api/teams") not in AGENT_ROUTES
    # PUT and DELETE only on the notes: Argus's own folder, a delete kept in its .trash.
    assert all(method in ("GET", "POST") or path.startswith("/api/notes") for method, path in AGENT_ROUTES)
    assert not any(path.startswith("/api/fs") or path.startswith("/api/devices")
                   for _, path in AGENT_ROUTES)
    assert ("POST", "/api/ask/{ident}/answer") not in AGENT_ROUTES


def test_it_may_work_the_todo_list_but_not_empty_it(agent, app_with_agent):
    """'Work on #1 and mark it done': read, add, move along — and the move is signed."""
    from fastapi.testclient import TestClient
    import tempfile
    from pathlib import Path
    app_with_agent.state.todo = Path(tempfile.mkdtemp()) / "todo.json"
    person = TestClient(app_with_agent)
    person.headers.update({"authorization": "Bearer " + "m" * 64})
    first = person.post("/api/todo", json={"note": "fix the parser"}).json()
    person.post("/api/todo", json={"note": "write the docs"})
    listed = agent.get("/api/todo").json()["items"]
    assert {x["n"]: x["note"] for x in listed} == {1: "fix the parser", 2: "write the docs"}, "numbers in the order written"
    moved = agent.patch("/api/todo/%231", json={"status": "doing", "by": "pippo-claude"}).json()
    assert moved["id"] == first["id"] and moved["status"] == "doing" and moved["by"] == "pippo-claude"
    assert agent.patch("/api/todo/1", json={"status": "done", "by": "pippo-claude"}).json()["status"] == "done"
    assert agent.post("/api/todo", json={"note": "found while fixing"}).json()["n"] == 3
    assert agent.delete(f"/api/todo/{first['id']}").status_code == 403, "removing one is the person's"
    assert person.patch("/api/todo/1", json={"status": "open", "by": "someone"}).json()["by"] == "", "only an agent signs"
