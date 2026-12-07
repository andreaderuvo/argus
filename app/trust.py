"""Trusting a team's folder in the agent before starting it there — what you would answer "yes" to.

Claude Code and Codex both ask, the first time they start in a folder, whether to trust it. A team
starting three agents in a new folder met three questions, and the first prompt Argus typed landed
in the question instead of reaching the agent (reported 2026-10-07: "the agents don't start, they
ask questions"). Starting a team in a folder is already the decision; this records it where each
agent keeps it, exactly as answering the question would:

- Codex: `[projects."<folder>"] trust_level = "trusted"` in `~/.codex/config.toml` (appended, the
  file kept otherwise as it is, a copy kept before the first change);
- Claude Code: `projects["<folder>"].hasTrustDialogAccepted = true` in `~/.claude.json`, written
  atomically. A running Claude rewrites that file from its own copy now and then and may drop the
  key later; by then the new session has read it, which is all this is for.

Both are best effort: if a file cannot be read, the agent asks, as before — and since the first
prompt now travels on the agent's command line rather than being typed, answering it is enough.

Every agent Argus starts or restarts too (2026-12-07: "when we restart Claude I have to press yes, I trust the
folder — not automatic at all"): `launch.start`/`respawn` call `before_start`, which `main` points here, unless
Settings → Agents → *Trust the folder an agent starts in* is off (`trustFolders`). Gemini keeps its answer in
`~/.gemini/trustedFolders.json`. Measured on Claude 2.1.337 with an isolated config: a folder marked so opens
with no question, the home folder included, and so does everything under a trusted folder.
"""

from __future__ import annotations

import json
import os
from pathlib import Path


PREF = "trustFolders"          # Settings → Agents; missing means on


def wanted(prefs_doc: dict | None) -> bool:
    """Whether Argus trusts the folder of an agent it starts: on unless the person turned it off."""
    if os.environ.get("ARGUS_TRUST_FOLDERS") == "off":
        return False
    return (prefs_doc or {}).get(PREF) is not False


def trust(folder: str, program: str, home: Path | None = None, env: dict | None = None) -> bool:
    """Record `folder` as trusted for `program` ('claude', 'codex', 'gemini' or 'agy'). Returns whether it wrote."""
    env = os.environ if env is None else env
    home = home or Path.home()
    folder = str(Path(folder).resolve())
    program = os.path.basename(program or "")
    try:
        if program == "codex":
            base = Path(env["CODEX_HOME"]) if env.get("CODEX_HOME") else home / ".codex"
            return _codex(base / "config.toml", folder)
        if program == "claude":
            base = Path(env["CLAUDE_CONFIG_DIR"]) if env.get("CLAUDE_CONFIG_DIR") else home
            return _claude(base / ".claude.json", folder)
        if program == "gemini":
            return _gemini(home / ".gemini" / "trustedFolders.json", folder)
        if program in ("agy", "antigravity"):
            return _antigravity(home / ".gemini" / "antigravity-cli" / "settings.json", folder)
    except (OSError, ValueError):
        return False
    return False


def _codex(conf: Path, folder: str) -> bool:
    if not conf.parent.is_dir():
        return False
    text = conf.read_text() if conf.exists() else ""
    header = f'[projects."{folder}"]'
    if header in text:
        return False                           # trusted or not, that is the person's own answer
    from .wiring import _keep_a_copy
    if conf.exists():
        _keep_a_copy(conf)
    with open(conf, "a") as f:
        f.write(("" if text.endswith("\n") or not text else "\n") + f'\n{header}\ntrust_level = "trusted"\n')
    return True


def _claude(state: Path, folder: str) -> bool:
    # Every running Claude rewrites this file: replaced only if nobody wrote it since it was read,
    # else read again — or a Claude's write in between would be undone by ours.
    for _ in range(5):
        if not state.exists():
            return False
        read_at = state.stat().st_mtime_ns
        doc = json.loads(state.read_text())
        projects = doc.setdefault("projects", {})
        entry = projects.setdefault(folder, {})
        if entry.get("hasTrustDialogAccepted"):
            return False
        entry["hasTrustDialogAccepted"] = True
        tmp = state.with_name(state.name + ".argus-tmp")
        tmp.write_text(json.dumps(doc, indent=2))
        os.chmod(tmp, state.stat().st_mode & 0o777)
        if state.stat().st_mtime_ns != read_at:
            tmp.unlink()
            continue
        tmp.replace(state)
        return True
    return False


def _gemini(path: Path, folder: str) -> bool:
    if not path.parent.is_dir():
        return False                           # no Gemini set up here
    doc = json.loads(path.read_text()) if path.exists() else {}
    if not isinstance(doc, dict) or folder in doc:
        return False                           # trusted or not, that is the person's own answer
    doc[folder] = "TRUST_FOLDER"
    tmp = path.with_name(path.name + ".argus-tmp")
    tmp.write_text(json.dumps(doc, indent=2))
    tmp.replace(path)
    return True


def _antigravity(path: Path, folder: str) -> bool:
    """Antigravity CLI: `trustedWorkspaces`, "folders you chose to trust when the CLI asked", in its
    settings.json (antigravity.google/docs/cli/reference/). The file is written 0600 by the CLI."""
    if not path.parent.is_dir():
        return False                           # no Antigravity set up here
    doc = json.loads(path.read_text()) if path.exists() else {}
    if not isinstance(doc, dict):
        return False
    have = doc.get("trustedWorkspaces")
    have = have if isinstance(have, list) else []
    if folder in have:
        return False
    doc["trustedWorkspaces"] = [*have, folder]
    tmp = path.with_name(path.name + ".argus-tmp")
    tmp.write_text(json.dumps(doc, indent=2))
    os.chmod(tmp, (path.stat().st_mode & 0o777) if path.exists() else 0o600)
    tmp.replace(path)
    return True


FIRST_PROMPT = {"claude": "{cmd} {prompt}", "codex": "{cmd} {prompt}", "gemini": "{cmd} -i {prompt}",
                "agy": "{cmd} -i {prompt}"}


def with_first_prompt(command: str, program: str, prompt: str) -> str | None:
    """The launch line with the first instruction on it — `claude "…"`, `codex "…"`, `gemini -i "…"`
    — so the agent runs it once it is ready, whatever it asks first. None for anything else, which
    is then started and typed into as before."""
    shape = FIRST_PROMPT.get(program)
    if not shape:
        return None
    from .launch import shell_quote
    return shape.format(cmd=command.rstrip(), prompt=shell_quote(prompt))

