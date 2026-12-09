"""Bringing agents back after the tmux server that held them has gone.

tmux keeps a session alive through a closed browser, a dropped ssh and a restart of Argus —
but not through a reboot, or the death of the tmux server itself: every process on it dies,
and with it the list of what was running where. herdr answers this the honest way, which is
also the only way: the processes cannot survive, but the *conversations* can, because every
agent keeps its own on disk and can be told to resume one.

So the server keeps a register of the agents it sees (`agents-seen.json` beside the config):
per session, the folder, the agent, the flags it was started with, and the conversation it is
in. Claude Code keeps it in `~/.claude/sessions/<pid>.json` (read first), and says it at the end
of every turn through its hook (`argus-bell`); Codex keeps the file of its conversation open, and the id
is in that file's name. Nothing is guessed: an agent whose conversation is not known comes back
as a new conversation in the same folder, and says so.

What counts as lost is decided by the tmux server, not by the session: a session that is gone
while the same server is still up ended on purpose — someone typed `exit`, or killed it — and is
simply forgotten. Only when the server itself changed (a different pid or start time, or none at
all) are the sessions it held, and does not hold any more, offered back.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from pathlib import Path

from . import procs, tmux
from .agentstate import INTERPRETER, KNOWN, agent_in, parse_ps

KEEP_LOST = 14 * 86400          # a loss nobody acted on for two weeks is not going to be
MAX_AT_ONCE = 20

# Flags worth carrying over, per agent; anything else on the old command line (a prompt, a
# --print, an old --resume) is dropped. Valued flags take the next word with them.
FLAGS = {
    "claude": ({"--dangerously-skip-permissions", "--verbose", "--ide"},
               {"--model", "--permission-mode", "--add-dir", "--agent", "--settings", "--mcp-config"}),
    "codex": ({"--full-auto", "--dangerously-bypass-approvals-and-sandbox", "--yolo", "--search"},
              {"-m", "--model", "-s", "--sandbox", "-a", "--ask-for-approval", "-p", "--profile"}),
    "agy": ({"--dangerously-skip-permissions", "--sandbox"}, {"--mode", "--model", "--effort", "--add-dir"}),
}
FLAGS["antigravity"] = FLAGS["agy"]
RESUME_FLAGS = {"agy": ("--conversation", "--resume", "-r")}
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def default_store(config_path: Path) -> Path:
    return config_path.parent / "agents-seen.json"


def boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return ""


def _tmux(sock: tmux.Socket, *args: str) -> subprocess.CompletedProcess | None:
    env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
    try:
        return subprocess.run(["tmux", *sock.args(), *args], capture_output=True, text=True, timeout=5, env=env)
    except (OSError, subprocess.SubprocessError):
        return None


def server_identity(sock: tmux.Socket) -> tuple[bool, str | None]:
    """(answered, identity): the server's pid and start time. `answered` is false when tmux
    could not be asked at all — a timeout is not a dead server, and must not be read as one,
    or one slow moment would declare every session lost. A server that is not running answers,
    with identity None. Asked through list-sessions, which needs no client attached."""
    p = _tmux(sock, "list-sessions", "-F", "#{pid}:#{start_time}")
    if p is None:
        return False, None
    if p.returncode == 0:
        first = p.stdout.strip().splitlines()[:1]
        return (True, first[0]) if first else (True, None)
    # The same words the session list uses for "no server", including a server caught ending
    # ("server exited unexpectedly", "lost server") — which is what GitHub's tmux said right after
    # a kill-server, where this one said "no server running".
    if tmux.is_no_server(p.stderr or ""):
        return True, None
    return False, None


def _descendants(root: int, tree: dict) -> list[int]:
    children: dict[int, list[int]] = {}
    for pid, (ppid, _argv) in tree.items():
        children.setdefault(ppid, []).append(pid)
    out, stack = [], [root]
    while stack:
        pid = stack.pop()
        if pid in out:
            continue
        out.append(pid)
        stack.extend(children.get(pid, ()))
    return out


def codex_conversation(pids: list[int]) -> str | None:
    """The conversation a Codex is in: the newest `rollout-…-<uuid>.jsonl` it holds open."""
    best = (0.0, None)
    for pid in pids:
        try:
            fds = os.listdir(f"/proc/{pid}/fd")
        except OSError:
            continue
        for fd in fds:
            try:
                target = os.readlink(f"/proc/{pid}/fd/{fd}")
            except OSError:
                continue
            if "/.codex/sessions/" not in target or not target.endswith(".jsonl"):
                continue
            found = UUID.findall(os.path.basename(target))
            if not found:
                continue
            try:
                when = os.stat(target).st_mtime
            except OSError:
                when = 0.0
            if when >= best[0]:
                best = (when, found[-1])
    return best[1]


def claude_conversation(pid: int, home: str | None = None) -> str | None:
    """The conversation a Claude Code process is in, from the file it keeps for itself:
    `~/.claude/sessions/<pid>.json` (`sessionId`, rewritten on /clear and /resume). Needs no hook — a session
    whose hook never spoke ("which conversation it is in is not known", 2026-11-19) is still known. Taken
    only when the file's `procStart` is this process's start, so a recycled pid never hands over another's."""
    home = home or os.path.expanduser("~")
    try:
        with open(os.path.join(home, ".claude", "sessions", f"{pid}.json"), encoding="utf-8") as f:
            said = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(said, dict):
        return None
    conv = str(said.get("sessionId") or "")
    if not UUID.fullmatch(conv):
        return None
    start = said.get("procStart")
    if start is not None:
        try:
            with open(f"/proc/{pid}/stat", encoding="utf-8") as f:
                if f.read().rsplit(")", 1)[1].split()[19] != str(start):
                    return None
        except (OSError, IndexError):
            return None
    return conv


ROLLOUT_AT = re.compile(r"rollout-(\d{4})-(\d\d)-(\d\d)T(\d\d)-(\d\d)-(\d\d)-([0-9a-f-]{36})\.jsonl$")


def codex_started(pid: int, cwd: str, home: str | None = None, slack: float = 10.0) -> str | None:
    """The conversation a Codex began when it started: Codex keeps no file open between turns (only a lock),
    so the one it holds is rarely there to read. It names its rollout after the moment it began —
    `rollout-YYYY-MM-DDTHH-MM-SS-<uuid>.jsonl`, local time — a second after the process starts. The one within
    `slack` seconds of this process's start, begun in the same folder, is its conversation ("which conversation it
    is in is not known", 2026-11-23: the hooks had given a Codex another session's id)."""
    import datetime
    import glob
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as f:
            ticks = int(f.read().rsplit(")", 1)[1].split()[19])
        with open("/proc/stat", encoding="utf-8") as f:
            boot = next(float(l.split()[1]) for l in f if l.startswith("btime "))
    except (OSError, StopIteration, IndexError, ValueError):
        return None
    began = boot + ticks / (os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100)
    day = datetime.datetime.fromtimestamp(began)
    home = home or os.path.expanduser("~")
    best: tuple[float, str] | None = None
    for d in {day, day - datetime.timedelta(seconds=slack), day + datetime.timedelta(seconds=slack)}:
        for path in glob.glob(f"{home}/.codex/sessions/{d:%Y/%m/%d}/rollout-*.jsonl"):
            m = ROLLOUT_AT.search(path)
            if not m:
                continue
            at = datetime.datetime(*map(int, m.groups()[:6])).timestamp()
            off = abs(at - began)
            if off > slack or (best and off >= best[0]):
                continue
            try:
                with open(path, encoding="utf-8") as f:
                    head = f.read(4096)
            except OSError:
                continue
            if cwd and f'"cwd":"{cwd}"' not in head.replace('": "', '":"'):
                continue
            best = (off, m.group(7))
    return best[1] if best else None


def flags_of(agent: str, argv: list[str]) -> list[str]:
    plain, valued = FLAGS.get(agent, (set(), set()))
    out, i = [], 0
    while i < len(argv):
        word = argv[i]
        key = word.split("=", 1)[0]
        if key in plain:
            out.append(word)
        elif key in valued:
            if "=" in word:
                out.append(word)
            elif i + 1 < len(argv):
                out += [word, argv[i + 1]]
                i += 1
        i += 1
    return out


def snapshot(sock: tmux.Socket, names: frozenset[str], told: dict[str, str]) -> dict[str, dict] | None:
    """Every session with an agent in it, as it is now; None if tmux could not be read.
    `told` is session -> conversation id, as the agents' hooks reported it."""
    p = _tmux(sock, "list-panes", "-a", "-F", "#{session_name}\t#{pane_pid}\t#{pane_current_path}")
    if p is None or p.returncode != 0:
        return None
    # /proc (app/procs.py), read fresh: every 30 s, and right after a server died is when it matters.
    tree = procs.tree(fresh_for=0)
    if tree is None:
        try:
            ps = subprocess.run(["ps", "-ww", "-eo", "pid=,ppid=,args="], capture_output=True, text=True, timeout=5)
            tree = parse_ps(ps.stdout) if ps.returncode == 0 else {}
        except (OSError, subprocess.SubprocessError):
            return None
    out: dict[str, dict] = {}
    for line in p.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) != 3 or not parts[1].isdigit() or parts[0] in out:
            continue
        session, pane_pid, pane_path = parts[0], int(parts[1]), parts[2]
        for pid in _descendants(pane_pid, tree):
            argv = tree.get(pid, (0, []))[1]
            agent = agent_in(argv, names)
            if not agent:
                continue
            # A node or python launcher: the agent's own words start after the script.
            words = argv[2:] if INTERPRETER.fullmatch(os.path.basename(argv[0])) else argv[1:]
            try:
                cwd = os.readlink(f"/proc/{pid}/cwd")
            except OSError:
                cwd = pane_path
            cwd = cwd.removesuffix(" (deleted)")
            conversation = None
            if agent == "codex":
                # `codex resume <id>` says it; else the file it holds open (rarely: only during a turn); else the
                # rollout begun when it started. The hooks' word last: it once gave a Codex another session's id.
                said = words[words.index("resume") + 1] if "resume" in words and words.index("resume") + 1 < len(words) else ""
                # Not through Codex's app-server daemon: one daemon serves every Codex, and holds the others' files.
                own = [q for q in _descendants(pid, tree) if "app-server" not in tree.get(q, (0, []))[1]]
                conversation = (said if UUID.fullmatch(said) else None) or codex_conversation(own) \
                    or codex_started(pid, cwd) or told.get(session)
            elif agent == "claude":
                # Its own file first: the hook's word can be missing (no plugin, or not yet a turn) or stale.
                conversation = claude_conversation(pid) or told.get(session)
                if not conversation:
                    for flag in ("--resume", "-r"):
                        if flag in words and words.index(flag) + 1 < len(words):
                            conversation = UUID.match(words[words.index(flag) + 1]) and words[words.index(flag) + 1]
            elif agent in ("agy", "antigravity"):
                # Its hooks say it (conversationId, wiring.AGY_EVENTS); else the id it was started on.
                conversation = told.get(session)
                for flag in RESUME_FLAGS["agy"]:
                    if not conversation and flag in words and words.index(flag) + 1 < len(words):
                        said = words[words.index(flag) + 1]
                        conversation = said if UUID.fullmatch(said) else None
            out[session] = {"agent": agent, "cwd": cwd, "flags": flags_of(agent, words),
                            "conversation": conversation or None, "seen": time.time()}
            break
    return out


def command_for(record: dict) -> tuple[str, str]:
    """(shell line, how) to bring a recorded agent back. `how` is what the page says about it:
    `resume` — the same conversation; `fresh` — a new one, in the same folder."""
    agent = record.get("agent") or ""
    if not re.fullmatch(r"[A-Za-z0-9._-]+", agent):
        raise ValueError("not an agent name")
    flags = [tmux_quote(f) for f in record.get("flags") or []]
    conv = record.get("conversation")
    if conv and not UUID.fullmatch(conv):
        conv = None
    if agent == "claude" and conv:
        return " ".join(["claude", "--resume", conv, *flags]), "resume"
    if agent == "codex" and conv:
        return " ".join(["codex", "resume", *flags, conv]), "resume"
    if agent in ("agy", "antigravity") and conv:
        return " ".join([agent, "--conversation", conv, *flags]), "resume"
    return " ".join([agent, *flags]), "fresh"


def tmux_quote(s: str) -> str:
    return s if re.fullmatch(r"[A-Za-z0-9._/:=@+-]+", s) else "'" + s.replace("'", "'\\''") + "'"


class Ledger:
    """The register, and the one decision it exists for: what is lost."""

    def __init__(self, path: Path | None):
        self.path = path
        self.data = {"server": None, "boot": "", "sessions": {}, "lost": {}}
        if path and path.exists():
            try:
                loaded = json.loads(path.read_text())
                if isinstance(loaded, dict):
                    self.data.update({k: loaded[k] for k in self.data if k in loaded})
            except (OSError, ValueError):
                pass

    def save(self) -> None:
        if not self.path:
            return
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1))
        os.replace(tmp, self.path)

    def observe(self, server: str | None, boot: str, now: dict[str, dict], alive: set[str],
                read_at: float | None = None) -> list[str]:
        """Fold one reading in. Returns the sessions that have just been found lost.

        `read_at` is when the reading began: a session brought back after that (its `seen` is
        later) is newer than the reading, which cannot know of it — it was taken while the server
        was down, and would have called the session lost again (CI, a slow runner, 2026-11-02)."""
        d = self.data
        found = []
        newer = lambda rec: read_at is not None and (rec or {}).get("seen", 0) > read_at  # noqa: E731
        changed = d.get("server") != server or (boot and d.get("boot") and boot != d.get("boot"))
        if changed:
            kept = {n: rec for n, rec in d["sessions"].items() if newer(rec)}
            for name, rec in d["sessions"].items():
                if name not in alive and not newer(rec):
                    d["lost"][name] = {**rec, "lost_at": time.time()}
                    found.append(name)
            d["sessions"] = kept
            if kept:
                # The reading is older than what was brought back: the server is not this one's.
                d["boot"] = boot or d.get("boot", "")
                self.save()
                return found
        else:
            for name in [n for n in d["sessions"] if n not in alive and not newer(d["sessions"][n])]:
                del d["sessions"][name]          # ended on purpose, on a server still up
        for name, rec in now.items():
            old = d["sessions"].get(name) or {}
            if not rec.get("conversation") and old.get("conversation") and old.get("agent") == rec.get("agent"):
                rec = {**rec, "conversation": old["conversation"]}
            d["sessions"][name] = rec
        for name in [n for n, rec in d["lost"].items()
                     if n in alive or time.time() - rec.get("lost_at", 0) > KEEP_LOST]:
            del d["lost"][name]
        d["server"], d["boot"] = server, boot or d.get("boot", "")
        self.save()
        return found

    def lost(self) -> list[dict]:
        out = []
        for name, rec in sorted(self.data["lost"].items(), key=lambda kv: -kv[1].get("seen", 0)):
            try:
                line, how = command_for(rec)
            except ValueError:
                continue
            out.append({"name": name, "agent": rec.get("agent"), "cwd": rec.get("cwd"),
                        "conversation": rec.get("conversation"), "how": how, "command": line,
                        "seen": rec.get("seen"), "lost_at": rec.get("lost_at")})
        return out

    def forget(self, names: list[str]) -> list[str]:
        gone = [n for n in names if self.data["lost"].pop(n, None) is not None]
        if gone:
            self.save()
        return gone


def read_now(sock: tmux.Socket, names: frozenset[str], told: dict[str, str]):
    """One reading: (answered, server, sessions-with-agents, all live session names)."""
    answered, server = server_identity(sock)
    if not answered:
        return False, None, {}, set()
    if server is None:
        return True, None, {}, set()
    current = snapshot(sock, names, told)
    if current is None:
        return False, None, {}, set()
    try:
        alive = {s["name"] for s in tmux.list_sessions(sock)}
    except Exception:
        return False, None, {}, set()
    return True, server, current, alive


def restart(sock: tmux.Socket, name: str, record: dict) -> tuple[str, str]:
    """The agent in session `name` ended and started again in its place, on the same conversation —
    and so on whatever version is installed now. Returns (how, the line it ran)."""
    line, how = command_for(record)
    folder = record.get("cwd") if record.get("cwd") and os.path.isdir(record["cwd"]) else None
    from . import launch
    launch.respawn(sock, name, folder, line)
    return how, line


def bring_back(sock: tmux.Socket, record: dict, name: str, home: str) -> str:
    """Start it again, under its old name, in its old folder. Returns how ('resume'/'fresh')."""
    line, how = command_for(record)
    folder = record.get("cwd") if record.get("cwd") and os.path.isdir(record["cwd"]) else home
    from . import launch
    launch.start(sock, name, folder, line)
    return how
