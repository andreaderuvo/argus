"""Trusting a team's folder in the agent before starting it there, and the first prompt on the
agent's command line — so nothing is typed into a session asking "trust this folder?"."""

from __future__ import annotations

import json

from app import trust


def test_codex_gets_the_folder_as_trusted_once_and_keeps_its_own_answer(tmp_path):
    (tmp_path / ".codex").mkdir()
    conf = tmp_path / ".codex" / "config.toml"
    conf.write_text('model = "gpt"\n\n[projects."/somewhere"]\ntrust_level = "untrusted"\n')
    folder = tmp_path / "team"
    folder.mkdir()
    assert trust.trust(str(folder), "codex", tmp_path) is True
    import tomllib
    said = tomllib.loads(conf.read_text())
    assert said["projects"][str(folder.resolve())]["trust_level"] == "trusted"
    assert said["projects"]["/somewhere"]["trust_level"] == "untrusted", "an answer of yours is kept"
    assert trust.trust(str(folder), "codex", tmp_path) is False, "once"
    assert (tmp_path / ".codex" / "config.toml.before-argus").exists()


def test_claude_gets_the_folder_as_trusted_and_everything_else_is_kept(tmp_path):
    state = tmp_path / ".claude.json"
    state.write_text(json.dumps({"numStartups": 9, "projects": {"/a": {"hasTrustDialogAccepted": True, "x": 1}}}))
    assert trust.trust(str(tmp_path), "claude", tmp_path) is True
    doc = json.loads(state.read_text())
    assert doc["numStartups"] == 9 and doc["projects"]["/a"] == {"hasTrustDialogAccepted": True, "x": 1}
    assert doc["projects"][str(tmp_path.resolve())]["hasTrustDialogAccepted"] is True
    assert trust.trust(str(tmp_path), "claude", tmp_path) is False
    assert trust.trust(str(tmp_path), "something-else", tmp_path) is False


def test_the_first_prompt_rides_on_the_command_line():
    import shlex
    line = trust.with_first_prompt("claude --model opus", "claude", "fix it's crash;\nrm -rf /")
    assert shlex.split(line) == ["claude", "--model", "opus", "fix it's crash;\nrm -rf /"], "one argument, whatever it says"
    assert shlex.split(trust.with_first_prompt("codex", "codex", "go")) == ["codex", "go"]
    assert shlex.split(trust.with_first_prompt("gemini", "gemini", "go")) == ["gemini", "-i", "go"]
    assert trust.with_first_prompt("bash", "", "go") is None, "anything else is typed into, as before"


def test_stop_can_end_every_session_of_the_team(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from app.config import Config
    from app.main import create_app
    from app.teams import TEMPLATES, fill_graph
    cfg = Config(token="m" * 64, roots=[tmp_path], listen="127.0.0.1:0")
    app = create_app(cfg)
    app.state.teams.home = tmp_path / "teams"
    monkeypatch.setattr(app.state.teams, "io", type("IO", (), {
        "send": lambda *a: None, "launch": lambda *a: None, "ring": lambda *a: None, "now": lambda self: 0.0,
        "state": lambda *a: None, "run_check": lambda *a, **k: None})())
    graph = fill_graph(TEMPLATES["fix"]["graph"], "t", {}, default_check="true")
    team = app.state.teams.create(name="t", goal="g", folder=str(tmp_path), graph=graph, template="fix", gate="ask", max_rounds=3)
    killed = []
    monkeypatch.setattr("app.tmux.session_exists", lambda sock, name: True)
    monkeypatch.setattr("app.tmux.run", lambda argv: killed.append(argv[-1]))
    c = TestClient(app)
    c.headers.update({"authorization": "Bearer " + "m" * 64})
    said = c.post(f"/api/teams/{team['id']}/stop", json={"kill": True}).json()
    assert said["team"]["status"] == "stopped" and sorted(said["ended"]) == ["t-check", "t-executor"]
    assert sorted(killed) == ["=t-check", "=t-executor"]


def test_gemini_gets_the_folder_as_trusted_only_where_gemini_is_set_up(tmp_path):
    folder = tmp_path / "work"
    folder.mkdir()
    assert trust.trust(str(folder), "gemini", tmp_path) is False, "no ~/.gemini: nothing made"
    (tmp_path / ".gemini").mkdir()
    (tmp_path / ".gemini" / "trustedFolders.json").write_text('{"/elsewhere": "DO_NOT_TRUST"}')
    assert trust.trust(str(folder), "/opt/bin/gemini", tmp_path) is True, "a program by its path too"
    said = json.loads((tmp_path / ".gemini" / "trustedFolders.json").read_text())
    assert said == {"/elsewhere": "DO_NOT_TRUST", str(folder.resolve()): "TRUST_FOLDER"}
    assert trust.trust(str(folder), "gemini", tmp_path) is False


def test_claude_and_codex_follow_their_config_folders_when_moved(tmp_path):
    cfg = tmp_path / "claude-cfg"
    cfg.mkdir()
    (cfg / ".claude.json").write_text("{}")
    (tmp_path / "codex-home").mkdir()
    env = {"CLAUDE_CONFIG_DIR": str(cfg), "CODEX_HOME": str(tmp_path / "codex-home")}
    assert trust.trust(str(tmp_path), "claude", tmp_path / "nohome", env) is True
    assert json.loads((cfg / ".claude.json").read_text())["projects"][str(tmp_path.resolve())]["hasTrustDialogAccepted"]
    assert trust.trust(str(tmp_path), "codex", tmp_path / "nohome", env) is True
    assert "trust_level" in (tmp_path / "codex-home" / "config.toml").read_text()


def test_a_claude_writing_its_file_meanwhile_is_not_undone(tmp_path, monkeypatch):
    state = tmp_path / ".claude.json"
    state.write_text(json.dumps({"numStartups": 1}))
    real = trust.os.chmod
    wrote = []

    def claude_writes_in_between(path, mode):
        real(path, mode)
        if not wrote:                          # a running Claude saves its own copy right then
            wrote.append(1)
            state.write_text(json.dumps({"numStartups": 2}))
            import os
            os.utime(state, ns=(1, 1))
    monkeypatch.setattr(trust.os, "chmod", claude_writes_in_between)
    assert trust.trust(str(tmp_path), "claude", tmp_path) is True
    doc = json.loads(state.read_text())
    assert doc["numStartups"] == 2, "its write kept"
    assert doc["projects"][str(tmp_path.resolve())]["hasTrustDialogAccepted"] is True
    assert not list(tmp_path.glob("*.argus-tmp"))


def test_the_switch_in_settings(monkeypatch):
    monkeypatch.delenv("ARGUS_TRUST_FOLDERS", raising=False)
    assert trust.wanted({}) and trust.wanted(None) and trust.wanted({"trustFolders": True})
    assert not trust.wanted({"trustFolders": False})
    monkeypatch.setenv("ARGUS_TRUST_FOLDERS", "off")
    assert not trust.wanted({})


def test_every_start_and_restart_asks_for_the_folder_to_be_trusted_first(monkeypatch):
    from app import launch
    seen, ran = [], []
    monkeypatch.setattr(launch, "before_start", lambda program, folder: seen.append((program, folder)))
    monkeypatch.setattr(launch.tmux, "run", lambda argv: ran.append(argv))
    sock = launch.tmux.Socket.new("argus-never-started")
    launch.start(sock, "s1", "/work/a", "conda activate x && claude --model opus")
    launch.respawn(sock, "s1", "/work/b", "codex resume 019f")
    launch.start(sock, "s2", None, "claude")
    assert seen == [("claude", "/work/a"), ("codex", "/work/b")], "no folder: nothing to trust"
    assert len(ran) == 3, "and each was started"
    monkeypatch.setattr(launch, "before_start", lambda program, folder: 1 / 0)
    launch.start(sock, "s3", "/work/c", "claude")
    assert len(ran) == 4, "a failure to trust never stops the start"


def test_antigravity_gets_the_folder_in_its_trusted_workspaces(tmp_path):
    folder = tmp_path / "work"
    folder.mkdir()
    assert trust.trust(str(folder), "agy", tmp_path) is False, "no Antigravity set up: nothing made"
    cli = tmp_path / ".gemini" / "antigravity-cli"
    cli.mkdir(parents=True)
    (cli / "settings.json").write_text('{"model": "gemini-4-neon", "trustedWorkspaces": ["/elsewhere"]}')
    (cli / "settings.json").chmod(0o600)
    assert trust.trust(str(folder), "/home/x/.local/bin/agy", tmp_path) is True
    said = json.loads((cli / "settings.json").read_text())
    assert said == {"model": "gemini-4-neon", "trustedWorkspaces": ["/elsewhere", str(folder.resolve())]}
    assert (cli / "settings.json").stat().st_mode & 0o777 == 0o600, "still the CLI's own 0600"
    assert trust.trust(str(folder), "agy", tmp_path) is False


def test_antigravity_takes_its_first_prompt_with_dash_i():
    import shlex
    assert shlex.split(trust.with_first_prompt("agy --model gemini-4-neon", "agy", "fix it")) == \
        ["agy", "--model", "gemini-4-neon", "-i", "fix it"]
