"""Argus silenced (`prefs.silent`, the header's bell): a bell is kept and listed, signed `silent`, and
nothing is sent on to argus-bridge's computers or ntfy."""

from __future__ import annotations

import json
import types

from app import bells


class Link:
    connected = True

    def __init__(self):
        self.sent = []
        self.offered = set()

    async def send(self, told):
        self.sent.append(told)


def request_with(tmp_path, silent):
    store = tmp_path / "prefs.json"
    store.write_text(json.dumps({"version": 1, "prefs": {"silent": True} if silent else {}}))
    link = Link()
    state = types.SimpleNamespace(prefs=store, computers={"mac": link})
    return types.SimpleNamespace(app=types.SimpleNamespace(state=state)), link


def test_a_silenced_argus_keeps_the_bell_and_sends_it_nowhere(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(bells.asyncio, "ensure_future", lambda coro: (sent.append("computer"), coro.close(), _Done())[-1])
    monkeypatch.setattr(bells, "dispatch_ntfy", lambda request, bell: sent.append(("ntfy", bell)))
    request, _ = request_with(tmp_path, silent=True)
    bell = bells.rung(request, "done", session="aligner", text="all 42 samples aligned")
    assert bell["silent"] is True
    assert list(bells.store(request)["list"])[-1]["seq"] == bell["seq"]
    assert sent == []

    request, _ = request_with(tmp_path, silent=False)
    bell = bells.rung(request, "done", session="aligner", text="all 42 samples aligned")
    assert "silent" not in bell
    assert sent == [("ntfy", bell), "computer"]


class _Done:
    def add_done_callback(self, fn):
        pass


def test_unreadable_or_missing_prefs_are_not_silence(tmp_path):
    app = types.SimpleNamespace(state=types.SimpleNamespace(prefs=tmp_path / "missing.json"))
    assert bells.silenced(app) is False
    (tmp_path / "bad.json").write_text("{not json")
    app.state.prefs = tmp_path / "bad.json"
    assert bells.silenced(app) is False
    assert bells.silenced(types.SimpleNamespace(state=types.SimpleNamespace())) is False
