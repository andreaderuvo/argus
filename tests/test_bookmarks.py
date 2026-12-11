"""Bookmarks (app/bookmarks.py): web addresses kept with a description, for every desk and device,
added by hand or by an agent ("put it in the bookmarks with a short description")."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import bookmarks, consent
from app.config import Config
from app.main import create_app

ROOT = Path(__file__).resolve().parents[1]
MASTER = {"authorization": "Bearer " + "m" * 64}
AGENT = {"authorization": "Bearer " + "a" * 64}


def make(tmp_path, **kw):
    cfg = Config(token="m" * 64, roots=[tmp_path], listen="127.0.0.1:0", **kw)
    cfg.agents = [{"name": "in-session", "token": "a" * 64}]
    cfg.bookmarks_store = tmp_path / "bookmarks.json"
    return create_app(cfg)


# ------------------------------------------------------------------------------- the store

def test_only_web_addresses_are_kept():
    assert bookmarks.clean_url(" https://example.com/x ") == "https://example.com/x"
    assert bookmarks.clean_url("example.com/docs") == "https://example.com/docs", "a bare host gets https://"
    assert bookmarks.clean_url("http://localhost:8501/") == "http://localhost:8501/"
    for bad in ("", "javascript:alert(1)", "data:text/html,hi", "file:///etc/passwd", "/home/x", "ftp://example.com"):
        with pytest.raises(ValueError):
            bookmarks.clean_url(bad)


def test_the_same_address_twice_is_one_bookmark_with_its_words_brought_up_to_date():
    items, first, already = bookmarks.add([], "https://example.com/run", "Run", "the dashboard")
    assert not already and first["n"] == 1
    items, again, already = bookmarks.add(items, "https://example.com/run", "", "the dashboard of run 7", by="pippo")
    assert already and again is first and len(items) == 1
    assert again["title"] == "Run", "a blank title leaves the old one"
    assert again["note"] == "the dashboard of run 7" and again["by"] == "pippo"
    items, second, _ = bookmarks.add(items, "https://example.org", "Org")
    assert second["n"] == 2 and items[0] is second, "newest first, numbered in order"


def test_numbers_are_never_reused_and_find_takes_id_number_or_address():
    items, a, _ = bookmarks.add([], "https://a.example")
    items, b, _ = bookmarks.add(items, "https://b.example")
    items, gone = bookmarks.remove(items, "#1")
    assert gone is a
    items, c, _ = bookmarks.add(items, "https://c.example")
    assert c["n"] == 3
    assert bookmarks.find(items, "2") is b and bookmarks.find(items, b["id"]) is b
    assert bookmarks.find(items, "https://c.example") is c and bookmarks.find(items, "9") is None


def test_changing_the_address_to_one_already_kept_is_refused():
    items, a, _ = bookmarks.add([], "https://a.example")
    items, _, _ = bookmarks.add(items, "https://b.example")
    with pytest.raises(ValueError, match="already a bookmark"):
        bookmarks.change(items, a["id"], url="https://b.example")


def test_a_damaged_file_loses_only_what_cannot_be_read(tmp_path):
    store = tmp_path / "bookmarks.json"
    store.write_text('[{"url": "https://ok.example", "title": "ok"}, {"url": "javascript:x"}, 7]')
    assert [x["url"] for x in bookmarks.load(store)] == ["https://ok.example"]
    store.write_text("{not json")
    assert bookmarks.load(store) == []


# ------------------------------------------------------------------------------- the routes

def test_kept_changed_and_forgotten_through_the_api(tmp_path):
    with TestClient(make(tmp_path)) as c:
        made = c.post("/api/bookmarks", json={"url": "https://example.com/paper", "title": "Paper",
                                              "note": "the cgMLST paper"}, headers=MASTER).json()
        assert made["n"] == 1 and made["already"] is False and made["by"] == ""
        assert c.post("/api/bookmarks", json={"url": "https://example.com/paper"}, headers=MASTER).json()["already"]
        assert c.post("/api/bookmarks", json={"url": "javascript:alert(1)"}, headers=MASTER).status_code == 400
        changed = c.patch("/api/bookmarks/1", json={"note": "the paper, accepted"}, headers=MASTER).json()
        assert changed["note"] == "the paper, accepted" and changed["title"] == "Paper"
        assert c.patch("/api/bookmarks/9", json={"note": "x"}, headers=MASTER).status_code == 404
        assert c.delete(f"/api/bookmarks/{made['id']}", headers=MASTER).json()["n"] == 1
        assert c.get("/api/bookmarks", headers=MASTER).json()["items"] == []
        assert (tmp_path / "bookmarks.json").exists()


def test_an_agent_may_keep_and_change_one_signed_but_forgetting_one_is_asked(tmp_path):
    with TestClient(make(tmp_path)) as c:
        made = c.post("/api/bookmarks", json={"url": "https://example.com/dash", "title": "Dashboard",
                                              "note": "the run's dashboard", "by": "pippo-claude"}, headers=AGENT).json()
        assert made["by"] == "pippo-claude"
        assert c.get("/api/bookmarks", headers=AGENT).json()["items"][0]["note"] == "the run's dashboard"
        assert c.patch("/api/bookmarks/%231", json={"title": "Run 7", "by": "pippo-claude"}, headers=AGENT).json()["title"] == "Run 7"
        assert c.delete(f"/api/bookmarks/{made['id']}", headers=AGENT).status_code == 403
        assert c.post("/api/bookmarks", json={"url": "https://x.example", "by": "someone"}, headers=MASTER).json()["by"] == "", \
            "only an agent signs"

        req = c.post("/api/agent/request", json={"action": "bookmark_delete", "args": {"bookmark": "1"}}, headers=AGENT).json()
        assert req["state"] == "asked" and req["text"] == "forget bookmark #1: Run 7"
        ask = c.get("/api/asks", headers=MASTER).json()["asks"][0]
        c.post(f"/api/ask/{ask['id']}/answer", json={"answer": "Do it"}, headers=MASTER).raise_for_status()
        for _ in range(50):
            said = c.get(f"/api/agent/request/{req['id']}?wait=1", headers=AGENT).json()
            if said["state"] in ("done", "refused", "failed"):
                break
        assert said["state"] == "done"
        assert [x["url"] for x in c.get("/api/bookmarks", headers=AGENT).json()["items"]] == ["https://x.example"]

        refused = c.post("/api/agent/request", json={"action": "bookmark_delete", "args": {"bookmark": "42"}}, headers=AGENT)
        assert refused.status_code == 400 and "no bookmark 42" in refused.text


def test_kept_in_the_backup():
    from app import backup
    assert "bookmarks.json" in backup.STATE
    assert "bookmark_delete" in consent.ACTIONS


# ------------------------------------------------------------------------------- the agent's tools

def test_the_mcp_tools_say_it_in_words(tmp_path, monkeypatch):
    sys.path.insert(0, str(ROOT / "tools"))
    import argus_mcp

    class Fake:
        def __init__(self):
            self.items = []

        def me(self):
            return "pippo-claude"

        def bookmarks(self):
            return self.items

        def bookmark(self, url=None, title=None, note=None, ident=None, by=""):
            if ident is None:
                self.items, one, already = bookmarks.add(self.items, url, title, note, by)
                return {**one, "already": already}
            self.items, one = bookmarks.change(self.items, ident, url, title, note, by)
            return one

    a = Fake()
    said = argus_mcp.DO["bookmark_add"](a, {"url": "https://example.com/board", "title": "Board", "note": "the lab's board"})
    assert said.startswith("kept: #1 Board — https://example.com/board") and "the lab's board" in said and "pippo-claude" in said
    assert argus_mcp.DO["bookmark_add"](a, {"url": "https://example.com/board"}).startswith("already kept")
    argus_mcp.DO["bookmark_add"](a, {"url": "https://example.org/other"})
    assert "#2 https://example.org/other" in argus_mcp.DO["bookmarks"](a, {})
    assert argus_mcp.DO["bookmarks"](a, {"find": "lab board"}).count("#") == 1
    assert argus_mcp.DO["bookmarks"](a, {"find": "nothing like it"}) == "no bookmark matches that"
    assert argus_mcp.DO["bookmark_set"](a, {"bookmark": "#2", "note": "another"}).startswith("changed: #2")
