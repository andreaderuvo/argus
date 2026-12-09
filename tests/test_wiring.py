"""Setting the agents up to ring, and taking it back out.

These write into files that belong to the user, so what matters is not only that the
hooks appear: it is that nothing of theirs is lost, that doing it twice is inert, and
that an event they have already claimed is left exactly as it was.
"""

import json
import tomllib
from pathlib import Path

import pytest

from app import wiring

MINE = "il-mio-script.sh"


@pytest.fixture
def home(tmp_path: Path) -> Path:
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude/settings.json").write_text(json.dumps({
        "permissions": {"allow": ["Bash(*)"], "deny": ["Bash(rm -rf /)"]},
        "model": "opus",
        "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": MINE}]}]},
    }, indent=2))
    (tmp_path / ".codex").mkdir()
    (tmp_path / ".codex/config.toml").write_text(
        'model = "gpt"\npersonality = "pragmatic"\n\n[projects."/work"]\ntrust_level = "trusted"\n'
    )
    (tmp_path / ".gemini").mkdir()
    (tmp_path / ".gemini/settings.json").write_text(json.dumps({
        "general": {"vimMode": True},
        "hooks": {"PreToolUse": [{"matcher": "run_shell_command", "hooks": [{"type": "command", "command": MINE}]}]},
    }, indent=2))
    return tmp_path


def settings(home: Path) -> dict:
    return json.loads((home / wiring.CLAUDE_SETTINGS).read_text())


def gemini_settings(home: Path) -> dict:
    return json.loads((home / wiring.GEMINI_SETTINGS).read_text())


def codex(home: Path) -> dict:
    return tomllib.loads((home / wiring.CODEX_CONFIG).read_text())


def test_wiring_adds_the_hooks_and_keeps_everything_else(home):
    wiring.wire(home, True)

    hooks = settings(home)["hooks"]
    assert wiring.MARK in hooks["Stop"][0]["hooks"][0]["command"]
    assert wiring.MARK in hooks["Notification"][0]["hooks"][0]["command"]
    # Theirs, untouched.
    assert hooks["PreToolUse"][0]["hooks"][0]["command"] == MINE
    assert settings(home)["permissions"]["deny"] == ["Bash(rm -rf /)"]
    assert settings(home)["model"] == "opus"

    assert wiring.MARK in codex(home)["notify"][0]
    assert list(codex(home)["projects"]) == ["/work"]
    assert codex(home)["model"] == "gpt"


def test_notify_goes_before_the_first_table(home):
    """A bare key written after a `[table]` header belongs to that table, and codex would
    never see it — the file would look configured and do nothing."""
    wiring.wire(home, True)
    lines = (home / wiring.CODEX_CONFIG).read_text().splitlines()
    assert lines.index(next(l for l in lines if l.startswith("notify"))) < \
        lines.index(next(l for l in lines if l.startswith("[")))


def test_doing_it_twice_changes_nothing(home):
    wiring.wire(home, True)
    before = (home / wiring.CLAUDE_SETTINGS).read_text(), (home / wiring.CODEX_CONFIG).read_text()
    assert wiring.wire(home, True)["changed"] == []
    assert ((home / wiring.CLAUDE_SETTINGS).read_text(), (home / wiring.CODEX_CONFIG).read_text()) == before


def test_removing_takes_back_only_what_we_wrote(home):
    wiring.wire(home, True)
    wiring.wire(home, False)

    hooks = settings(home)["hooks"]
    assert list(hooks) == ["PreToolUse"], "their own hook has to survive"
    assert "notify" not in codex(home)
    assert list(codex(home)["projects"]) == ["/work"]
    assert not wiring.script_home(home).exists()
    assert all(not a["on"] for a in wiring.state(home)["agents"])


def test_an_event_they_already_use_is_left_alone(home):
    data = settings(home)
    data["hooks"]["Stop"] = [{"hooks": [{"type": "command", "command": MINE}]}]
    (home / wiring.CLAUDE_SETTINGS).write_text(json.dumps(data))

    said = wiring.wire(home, True)["changed"]
    assert any("left Stop alone" in s for s in said)
    assert settings(home)["hooks"]["Stop"][0]["hooks"][0]["command"] == MINE
    # The other one still gets wired: one clash does not abandon the job.
    assert wiring.MARK in settings(home)["hooks"]["Notification"][0]["hooks"][0]["command"]


def test_their_notify_is_left_alone_too(home):
    (home / wiring.CODEX_CONFIG).write_text('notify = ["mio.sh"]\n\n[projects."/work"]\n')
    said = wiring.wire(home, True)["changed"]
    assert any("left notify alone" in s for s in said)
    assert codex(home)["notify"] == ["mio.sh"]


def test_a_copy_is_kept_of_the_file_as_it_was(home):
    original = (home / wiring.CLAUDE_SETTINGS).read_text()
    wiring.wire(home, True)
    wiring.wire(home, False)
    wiring.wire(home, True)
    spare = home / (wiring.CLAUDE_SETTINGS + ".before-argus")
    assert spare.read_text() == original, "the copy is of the file before Argus, not before the last write"


def test_an_agent_that_is_not_installed_is_not_offered(tmp_path):
    assert wiring.state(tmp_path)["agents"] == []
    assert wiring.wire(tmp_path, True)["changed"][0].startswith("wrote ")


def test_unreadable_settings_are_refused_rather_than_replaced(home):
    (home / wiring.CLAUDE_SETTINGS).write_text("{ this is not json")
    with pytest.raises(ValueError):
        wiring.wire(home, True)
    assert (home / wiring.CLAUDE_SETTINGS).read_text() == "{ this is not json"


def test_where_is_offered_only_where_it_can_work(tmp_path):
    """Claude Code has a status line hook and can say which folder it considers current.
    Codex has no equivalent, and is listed as unable rather than offered a switch that does
    nothing."""
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".codex").mkdir()
    said = wiring.where_state(tmp_path)
    assert [(a["name"], a["on"], a.get("cannot", False)) for a in said["agents"]] == [
        ("claude", False, False), ("codex", False, True),
    ]


def test_wiring_where_is_additive_and_reversible(tmp_path):
    """It writes the status line hook, keeps the file as it was, and takes back only its
    own on the way out."""
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({"model": "opus"}) + "\n")

    on = wiring.wire_where(tmp_path, True)
    assert any("status line" in line for line in on["changed"])
    after = json.loads(settings.read_text())
    assert after["model"] == "opus"                       # nothing of theirs disturbed
    assert wiring.WHERE_MARK in after["statusLine"]["command"]
    assert (tmp_path / ".claude" / "settings.json.before-argus").exists()
    assert on["state"]["agents"][0]["on"] is True

    off = wiring.wire_where(tmp_path, False)
    assert any("back out" in line for line in off["changed"])
    assert "statusLine" not in json.loads(settings.read_text())


def test_a_status_line_you_wrote_is_left_alone(tmp_path):
    """Reported, never replaced — the file belongs to the person, not to us."""
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({"statusLine": {"type": "command", "command": "~/mine.sh"}}) + "\n")

    answer = wiring.wire_where(tmp_path, True)
    assert any("left the status line alone" in line for line in answer["changed"])
    assert json.loads(settings.read_text())["statusLine"]["command"] == "~/mine.sh"
    assert answer["state"]["agents"][0]["taken"] is True


def test_gemini_gets_the_same_two_hooks_under_its_own_names(home):
    wiring.wire(home, True)

    hooks = gemini_settings(home)["hooks"]
    assert wiring.MARK in hooks["AfterAgent"][0]["hooks"][0]["command"]
    assert wiring.MARK in hooks["Notification"][0]["hooks"][0]["command"]
    # Theirs, untouched — same guarantee as Claude Code's own PreToolUse.
    assert hooks["PreToolUse"][0]["hooks"][0]["command"] == MINE
    assert gemini_settings(home)["general"] == {"vimMode": True}


def test_gemini_removal_and_idempotency_match_claudes(home):
    wiring.wire(home, True)
    before = json.dumps(gemini_settings(home), sort_keys=True)
    wiring.wire(home, True)                              # doing it twice changes nothing
    assert json.dumps(gemini_settings(home), sort_keys=True) == before

    wiring.wire(home, False)
    hooks = gemini_settings(home)["hooks"]
    assert "AfterAgent" not in hooks and "Notification" not in hooks
    assert hooks["PreToolUse"][0]["hooks"][0]["command"] == MINE


def test_gemini_event_already_in_use_is_left_alone(home):
    data = gemini_settings(home)
    data["hooks"]["AfterAgent"] = [{"hooks": [{"type": "command", "command": MINE}]}]
    (home / wiring.GEMINI_SETTINGS).write_text(json.dumps(data))

    said = wiring.wire(home, True)["changed"]
    assert any("left AfterAgent alone" in s for s in said)
    assert gemini_settings(home)["hooks"]["AfterAgent"][0]["hooks"][0]["command"] == MINE
    # The other one still gets wired: one clash does not abandon the job.
    assert wiring.MARK in gemini_settings(home)["hooks"]["Notification"][0]["hooks"][0]["command"]


def test_gemini_is_reported_alongside_the_others(home):
    said = wiring.state(home)
    names = {a["name"] for a in said["agents"]}
    assert names == {"Claude Code", "Codex", "Gemini CLI"}


def test_gemini_unreadable_settings_are_refused_rather_than_replaced(home):
    (home / wiring.GEMINI_SETTINGS).write_text("{ not json at all")
    with pytest.raises(ValueError):
        wiring.wire(home, True)
    assert (home / wiring.GEMINI_SETTINGS).read_text() == "{ not json at all"


def test_gemini_not_installed_means_not_offered(tmp_path):
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude/settings.json").write_text("{}")
    names = {a["name"] for a in wiring.state(tmp_path)["agents"]}
    assert "Gemini CLI" not in names


# ------------------------------------------------------------------ Codex's own hooks

def test_codex_gets_claudes_hooks_in_its_own_file_and_keeps_notify(home):
    """Measured on Codex 0.160: ~/.codex/hooks.json, Claude's shape and event names. notify stays,
    because Codex runs a hook only once somebody has reviewed it in Codex."""
    said = wiring.wire(home, True)
    hooks = json.loads((home / wiring.CODEX_HOOKS).read_text())["hooks"]
    assert set(hooks) == {"UserPromptSubmit", "Stop", "PermissionRequest"}
    assert hooks["UserPromptSubmit"][0]["hooks"][0]["command"].endswith("argus-bell start")
    assert hooks["PermissionRequest"][0]["hooks"][0]["command"].endswith("argus-bell asking")
    assert "argus-bell" in codex(home)["notify"][0], "the end-of-turn ring while the hooks wait for review"
    assert any(x.startswith("Codex: added the Stop hook") for x in said["changed"])
    one = next(a for a in said["state"]["agents"] if a["name"] == "Codex")
    assert one["on"] and one["review"] is True
    assert "codex" not in wiring.ringing_agents(home), "not until its hooks are heard from"


def test_codex_hooks_come_back_out_and_leave_its_own(home):
    (home / wiring.CODEX_HOOKS).write_text(json.dumps({"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": MINE}]}]}}))
    wiring.wire(home, True)
    wiring.wire(home, False)
    hooks = json.loads((home / wiring.CODEX_HOOKS).read_text())["hooks"]
    assert hooks == {"PreToolUse": [{"hooks": [{"type": "command", "command": MINE}]}]}
    assert "notify" not in codex(home)


def test_the_bell_reads_codexs_payloads(tmp_path):
    """What a Codex hook hands over on stdin, as captured from a real one: a permission request
    names the command, and the end of a turn carries its last words."""
    import subprocess
    script = Path(__file__).resolve().parent.parent / "tools" / "argus-bell"
    seen = tmp_path / "seen"
    curl = tmp_path / "curl"
    curl.write_text(f'#!/bin/sh\nfor a; do case "$a" in {{*) printf "%s\\n" "$a" >> {seen};; esac; done\n')
    curl.chmod(0o755)
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin", "ARGUS_TOKEN": "t", "HOME": str(tmp_path)}
    asks = {"session_id": "01a1", "hook_event_name": "PermissionRequest", "tool_name": "Bash",
            "tool_input": {"command": "rm -rf build"}}
    stop = {"session_id": "01a1", "hook_event_name": "Stop", "last_assistant_message": "All 42 tests pass."}
    for why, payload in (("asking", asks), ("done", stop)):
        subprocess.run([str(script), why], input=json.dumps(payload), text=True, env=env, timeout=10)
    sent = [json.loads(x) for x in seen.read_text().splitlines()]
    assert sent[0]["text"] == "needs your permission to use Bash: rm -rf build" and sent[0]["conversation"] == "01a1"
    assert sent[1]["text"] == "All 42 tests pass." and sent[1]["why"] == "done"


def test_the_bell_sends_the_last_words_whole_with_their_lines(tmp_path):
    """They were cut at 200 characters and folded onto one line, so Needs you's Show all could only
    show the start: "Validation 31 is fully read, … about an hour. **What" (2026-11-04)."""
    import subprocess
    script = Path(__file__).resolve().parent.parent / "tools" / "argus-bell"
    seen = tmp_path / "seen"
    curl = tmp_path / "curl"
    curl.write_text(f'#!/bin/sh\nfor a; do case "$a" in {{*) printf "%s\\n" "$a" >> {seen};; esac; done\n')
    curl.chmod(0o755)
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin", "ARGUS_TOKEN": "t", "HOME": str(tmp_path)}
    words = ("Validation 31 is fully read, and nothing in it points to a real difference between the systems. "
             "A rebuild plus full validation 32 with the fixes is now running in the background, about an hour.\n\n"
             "**What I found**\n\n- the \"two\" pipelines agree on 412 loci\n- a back\\slash stays one")
    stop = {"session_id": "01a1", "hook_event_name": "Stop", "last_assistant_message": words}
    subprocess.run([str(script), "done"], input=json.dumps(stop), text=True, env=env, timeout=10)
    sent = json.loads(seen.read_text().splitlines()[0])
    assert sent["text"] == words, sent["text"]


def test_the_plugin_counts_as_wired(home):
    """`/plugin install argus@argus` carries the same hooks: Settings should not say "not wired"."""
    s = settings(home)
    s["enabledPlugins"] = {"argus@argus": True}
    (home / wiring.CLAUDE_SETTINGS).write_text(json.dumps(s))
    with open(home / wiring.CODEX_CONFIG, "a") as f:
        f.write('\n[plugins."argus@argus"]\nenabled = true\n')
    agents = {a["name"]: a for a in wiring.state(home)["agents"]}
    assert agents["Claude Code"]["on"] and agents["Claude Code"]["plugin"]
    assert agents["Codex"]["on"] and agents["Codex"]["plugin"] and agents["Codex"]["review"]
    assert "claude" in wiring.ringing_agents(home)


def test_antigravity_gets_a_named_hook_of_its_own_and_loses_only_that(home):
    """agy's hooks.json holds named hooks; ours is "argus", PreInvocation (a turn going on) and Stop (it ended),
    each printing a JSON object as agy wants. The person's own named hooks are never touched."""
    assert wiring._wire_agy(home, True, Path("/x/argus-bell")) == []       # no agy here: nothing written
    (home / wiring.AGY_HOME).mkdir(parents=True)
    path = home / wiring.AGY_HOOKS
    path.parent.mkdir(parents=True)
    theirs = {"lint": {"PostToolUse": [{"matcher": "run_command", "hooks": [{"command": MINE}]}]}}
    path.write_text(json.dumps(theirs))
    assert not wiring._agy_state(home)["on"]

    wiring.wire(home, True)
    data = json.loads(path.read_text())
    assert data["lint"] == theirs["lint"]
    assert [h["command"].split()[1] for h in data["argus"]["PreInvocation"] + data["argus"]["Stop"]] == ["start", "done"]
    assert all(h["command"].endswith("echo '{}'") for h in data["argus"]["Stop"])
    assert wiring._agy_state(home)["on"] and {"agy", "antigravity"} <= wiring.ringing_agents(home)
    assert wiring._wire_agy(home, True, wiring.script_home(home)) == []   # twice: nothing more

    wiring.wire(home, False)
    assert json.loads(path.read_text()) == theirs
    assert "agy" not in wiring.ringing_agents(home)
