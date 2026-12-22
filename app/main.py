"""CLI entry point: load the config, build the app, serve it."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import mimetypes
import re
import shutil
import signal
import subprocess
import sys
import time
import types
from pathlib import Path
from urllib.parse import urlsplit

import uvicorn
from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse, Response

from . import build, gitview, pluginstate, sshmount, themes, trust, viewerpacks
from . import (bookmarks, computers, needs, notes, turndiff, syncapi, agentflags, consent, readiness, teamlint, toolcopies, teams, teammermaid, wiring, agentstate, resume, announce, asks, bells, devices, favourites, files, fsops, gitwork, journal, labels,
               languages, launch, mounts, network, paths, ports, prefs, proxy, release, runner, runs,
               system, term, tmux, todo)
import httpx

from .auth import PROXY_COOKIE, TokenAuthMiddleware
from .config import Config, ConfigError, default_path
from .errors import ApiError
from .jsongzip import JsonGzip
from . import agentlook, agentupdate, backup, certs, minify, procs
from .safepath import Jail, PathError

VERSION = "0.1.0"
# In a checkout the assets live beside ``app``. Wheels put them inside it so the package is
# self-contained; accepting both keeps the source tree pleasantly flat without shipping a
# wheel whose server starts with "Frontend missing".
_HERE = Path(__file__).resolve().parent
STATIC_DIR = _HERE / "static" if (_HERE / "static").is_dir() else _HERE.parent / "static"
BUILTIN_LANG = STATIC_DIR / "lang"
BUILTIN_VIEWERS = STATIC_DIR / "viewers"
BUILTIN_THEMES = STATIC_DIR / "themes"

# Not every system's mime database knows these two, and getting them wrong is fatal:
# a module served as octet-stream is refused by the browser, and so is the manifest.
mimetypes.add_type("text/javascript", ".mjs")
mimetypes.add_type("application/manifest+json", ".webmanifest")

PLACEHOLDER = """<!doctype html>
<meta charset="utf-8">
<title>argus</title>
<style>body{font-family:ui-monospace,monospace;background:#0b0e14;color:#c5cad3;
display:grid;place-items:center;min-height:100vh;margin:0;padding:1.5rem}</style>
<div><h1>Frontend missing</h1><p>The API and the WebSocket are running, but
<code>static/index.html</code> is not there.</p></div>
"""


# What the API is, for whoever reads the spec rather than the app. Kept here rather than
# in a wiki page so it cannot drift away from the routes it describes.
ABOUT = """
Everything Argus does, it does through this API — the browser is one client of it, not a
privileged one. That is the whole extension story: a script, a cron job, an agent hook or
another machine can do anything the app can, with no plugin to install and nothing running
inside the page.

**Every route is behind the same token**, in an `Authorization: Bearer …` header or a
`?token=` query for the places a header cannot go — a WebSocket, an `<img>`, a page opened
directly. Anyone holding it can run anything you can: treat it like an SSH key.

**Everything lives under `/api`.** Nothing outside it answers with data, this document
included, so a single rule guards the lot.

The most useful thing to build against first is `POST /api/bell` — that is how an agent
tells you it has finished or wants you, and it needs nothing but curl.
"""

TAGS = [
    {"name": "Files", "description": "Reading the filesystem, previewing and searching it. Confined to the configured roots, canonicalised before the check, symlinks out of them refused."},
    {"name": "Writing", "description": "Making, moving, deleting, uploading. Every route here is off unless the server was started with `--allow-write`."},
    {"name": "Sessions", "description": "tmux: what exists, where it is, what it is showing, and how it looks. The terminal itself is a WebSocket."},
    {"name": "Agents", "description": "The Argus plugin in each agent on this machine — installed, which version, installing and updating it with a press, reloading it in the sessions at their prompt."},
    {"name": "Teams", "description": "Agents working on one goal in turns, directed by the server: whose turn it is, the check between turns, and when to stop or ask you."},
    {"name": "Notifications", "description": "Something has finished, or wants you. Post to it from an agent hook; read the stream to be told as it happens."},
    {"name": "Prompts", "description": "Working out what a path in a session refers to, so it can be opened."},
    {"name": "The machine", "description": "CPU, memory, disks, GPUs, and the ports that are listening."},
    {"name": "Ports", "description": "Standing in front of a service that only listens on loopback, one port at a time."},
    {"name": "Setup", "description": "What this server allows, which languages it has, and the tmux configuration it reads."},
]


class JournalMiddleware:
    """Record everything that changes something. Raw ASGI, to see the status without buffering
    the body."""

    # Reads are the overwhelming majority of the traffic and none of the interesting part.
    CHANGES = ("POST", "PUT", "PATCH", "DELETE")
    # …but the method is a poor proxy for "changed something". Searching is a POST because a
    # query goes in a body, and search-as-you-type filled the journal with a dozen identical
    # lines a second — which is precisely the file nobody opens that this was meant not to be.
    READS = ("/api/fs/locate", "/api/fs/usage")

    def __init__(self, app, store_of):
        self.app = app
        self.store_of = store_of

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope.get("path", "").startswith("/api"):
            return await self.app(scope, receive, send)

        started = time.monotonic()
        status = 0

        async def watched(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, watched)
        finally:
            # Two things go in the journal, and the second is the reason it is worth having:
            # anything that changed something, and anything that was refused — whatever method
            # it used. A break-in looks like a run of 401s from an address you do not know, and
            # a GET is what a scanner sends.
            worth_it = journal.refused(status) or (
                scope.get("method") in self.CHANGES and scope.get("path") not in self.READS
            )
            store = self.store_of()
            if worth_it and store:
                journal.record(store, scope, status, int((time.monotonic() - started) * 1000))


async def overview_of(app: FastAPI, watcher: dict | None = None) -> dict:
    """What a board needs, and nothing else.

    Deliberately cheap: no CPU sampling window, no `nvidia-smi`, no process list. Load
    average says as much about a busy machine as a 120ms CPU sample does and costs nothing
    to read, which matters when several boards ask several machines every few seconds.
    Everything here is a read of /proc plus two tmux calls: the sessions, and what the
    agents in them have declared about themselves.
    """
    cfg = app.state.cfg
    cores = os.cpu_count() or 1
    try:
        load1, load5, load15 = os.getloadavg()
    except OSError:
        load1 = load5 = load15 = 0.0
    try:
        mem = system.memory(Path("/proc/meminfo").read_text())
    except OSError:
        mem = {"pct": 0.0, "swap_pct": 0.0}
    try:
        up = float(Path("/proc/uptime").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        up = 0.0
    # Two different questions, and on a board of several Argus instances on one box the
    # machine's answer is the same for all of them while this one is not.
    serving = max(0.0, time.time() - getattr(app.state, "started", time.time()))

    # Only the disk in the most trouble: a board wants to know there is a problem, not to
    # inventory the filesystems.
    worst = None
    for root in cfg.roots:
        d = system.disk(root)
        if d and (worst is None or d["pct"] > worst["pct"]):
            worst = d

    try:
        sessions = await asyncio.to_thread(tmux.list_sessions, app.state.socket)
    except Exception:
        # A board asking about a machine whose tmux server is not running should see the
        # machine, with no sessions, rather than an error.
        sessions = []

    # And what the agents in them have said about themselves. One `list-panes` for the whole
    # server, so a machine with forty sessions costs a board what a machine with two does —
    # and nothing at all is inferred here: a session says `claude` because a hook wrote it,
    # never because a process tree looked like one. Guessing is for the window in front of
    # somebody, not for a tile on a wall.
    try:
        said = await asyncio.to_thread(tmux.declared, app.state.socket)
    except Exception:
        said = {}
    for one in sessions:
        told = said.get(one["name"])
        if told:
            one.update(told)

    # What has rung and not been collected: the reason to look at this machine rather than
    # another one.
    kept = getattr(app.state, "bells", None)
    ringing = {}
    for bell in list(kept["list"]) if kept else []:
        if bell.get("session"):
            ringing[bell["session"]] = bell.get("why")

    # What this machine offers to start and stop, with the overview rather than as a second
    # request: a board sweeping ten machines every five seconds should ask each of them once.
    # It also means a machine announcing itself carries the list, which is the only way a
    # board on the far side of a one-way network could ever know what it may ask for.
    try:
        offers = await asyncio.to_thread(runner.offered, cfg.runnable, app.state.socket)
    except Exception:
        offers = []

    # And the orchestrations, if any are running. A summary and never the graph: a board
    # sweeping ten machines every five seconds wants "three of four, one asking", and the
    # picture belongs on the machine where you can act on it. Absent entirely when nothing is
    # running, for the same reason `agent` is absent below — a key that is null everywhere
    # is a payload paying for a feature nobody switched on.
    watching = []
    for kept_run in getattr(app.state, "runs", {}).values():
        # Through the same reading as the page's: one place decides that a run has lost touch.
        run = runs.as_told(kept_run)
        agents = [a for step in run["steps"] for a in step["agents"]]
        watching.append({
            "id": run["id"],
            "name": run["name"],
            "state": run["state"],
            "done": sum(1 for a in agents if a["state"] == "done"),
            "agents": len(agents),
            "asking": sum(1 for a in agents if a["state"] == "asking"),
            "lost": sum(1 for a in agents if a["state"] == "lost"),
        })

    return {
        "name": os.uname().nodename,
        "version": VERSION,
        "runnable": offers,
        **({"runs": sorted(watching, key=lambda r: (r["state"] != "running", r["name"]))}
           if watching else {}),
        # About the key that asked, not about the config: two boards can hold two watcher
        # tokens with different permissions. `None` means the main token or this machine
        # announcing itself, and neither is a board being offered a button.
        # Two ways to be stoppable, and a machine only ever has one of them. A board that
        # polls holds a watcher token, and the answer is about that key. A machine that
        # announces itself has no watcher at all — its permission is `board_may_stop_argus`,
        # and saying so here is the only way the board can know to offer the button.
        "can_stop_argus": bool(watcher.get("may_stop_argus")) if watcher
        else bool(cfg.obey_board and cfg.board_may_stop_argus),
        "uptime": up,
        "serving": serving,
        "cores": cores,
        "load": [round(load1, 2), round(load5, 2), round(load15, 2)],
        "load_pct": round(100 * load1 / cores, 1),
        "memory_pct": round(mem.get("pct", 0.0), 1),
        "swap_pct": round(mem.get("swap_pct", 0.0), 1),
        "disk": worst and {"path": worst["path"], "pct": worst["pct"], "level": worst["level"]},
        "sessions": [
            {
                "name": s["name"],
                "windows": s.get("windows", 1),
                "attached": bool(s.get("attached")),
                "bell": ringing.get(s["name"]),
                # Only when something said so. A key per session that is null on every
                # machine where nobody has wired the hook is a payload paying for a feature
                # it is not using, and a board sweeps this every few seconds.
                **({"agent": s["agent"]} if s.get("agent") else {}),
                **({"model": s["model"]} if s.get("model") else {}),
            }
            for s in sessions
        ],
    }


async def sweeping_the_journal(store) -> None:
    """Write out swallowed refusals even when nothing else happens.

    `record` flushes them on the way past, which covers a machine somebody is using. A machine
    nobody is using is exactly where a run of refusals matters most, and there is no next
    request to ride on.
    """
    while True:
        await asyncio.sleep(journal.QUIET_FOR)
        try:
            if store:
                journal.flush_swallowed(store)
        except Exception:
            pass


DAY = 86400


def remind_todos(app: FastAPI, now: float | None = None) -> list[dict]:
    """Ring for every to-do whose reminder is due, once each: a bell (so ntfy, so the phone) that
    says what and when. Returns what rang."""
    store = getattr(app.state, "todo", None)
    if not store:
        return []
    items = todo.load(store)
    due = todo.reminders_due(items, now)
    if not due:
        return []
    for one in due:
        bells.rung(types.SimpleNamespace(app=app), "asking", text=f"⏰ {todo.reminder_words(one)}", todo=one["n"])
    todo.save(store, todo.mark_reminded(items, {x["id"] for x in due}, now))
    return due


async def reminding(app: FastAPI) -> None:
    """Every half minute: is a to-do's reminder due? A file read, nothing more, when none is."""
    while True:
        try:
            remind_todos(app)
        except Exception as e:      # a broken list must not end the loop that rings for it
            print(f"argus: to-do reminders: {e}", file=sys.stderr)
        await asyncio.sleep(30)


async def sweeping_the_drops(app: FastAPI) -> None:
    """Take out the old drops, if a number of days has been set.

    Once when the server starts and once a day after that. Not on a timer inside the drop
    itself: a machine left running for a month should still be tidying, and a machine
    restarted every morning should not have to wait until the evening for its first sweep.

    Every file it removes is named in the log. This deletes without asking — that is what
    was asked for — so what it did has to be readable afterwards.
    """
    while True:
        cfg = app.state.cfg
        folder = cfg.drops()
        if cfg.drop_keep_days and folder:
            try:
                gone = await asyncio.to_thread(fsops.sweep_drops, folder, cfg.drop_keep_days)
                for one in gone:
                    print(f"drops: removed {one} (older than {cfg.drop_keep_days} days)", flush=True)
            except Exception as e:                          # a tidy-up must never take the server with it
                print(f"drops: sweep failed: {e}", file=sys.stderr, flush=True)
        await asyncio.sleep(DAY)


def agent_changed(app: FastAPI, session: str, was: str | None, now: str, agent: str | None) -> None:
    """An agent's state changed. Stopping after working is its turn ending: that rings, unless
    its own hook already said so (bells.NEEDS). Starting again opens the next turn."""
    request = types.SimpleNamespace(app=app)
    if now == "working":
        bells.turn_began(request, session)
    elif (now == "waiting" and was == "working" and session not in app.state.agents.told
          and agent not in app.state.hooked_agents
          and not bells.quiet_team(app, session)
          and bells.repeat_of(request, "asking", session, "watch") is None):
        # Only for an agent with no hooks: one that has them says when it stops, in words, and
        # the pane going quiet is a much worse witness of the same thing (a long command's
        # output landing looked exactly like a turn ending).
        bells.rung(request, "asking", session=session, source="watch", agent=agent)


def _team_files(team: dict, change: dict) -> list[str]:
    """The team's own files inside the repository (its log), relative to it: not a turn's work."""
    try:
        return [str(Path(team["log"]).resolve().relative_to(Path(change["before"]["root"]).resolve()))]
    except (ValueError, KeyError, OSError):
        return []


def _not_the_team(team: dict, change: dict, said: dict | None) -> dict | None:
    own = set(_team_files(team, change))
    if not said or not own or not any(f["path"] in own for f in said["files"]):
        return said
    files = [f for f in said["files"] if f["path"] not in own]
    return {**said, "files": files, "added": sum(f["added"] for f in files), "removed": sum(f["removed"] for f in files)}


def teams_chat_of(team: dict, pictures: bool = False):
    """The Chat of a team (GET /api/teams/{id}/chat); with `pictures`, {turn index: change} instead."""
    try:
        text = Path(team["log"]).read_text(errors="replace")
    except OSError:
        text = ""
    nodes = {n["id"].upper(): n for n in team["graph"]["nodes"]}
    changes = {(c["who"], c["nth"]): c for c in team.get("changes") or [] if c.get("before") and c.get("after")}
    turns, counted, found = [], {}, {}
    for i, turn in enumerate(teams.parse_turns(text)):
        n = nodes.get(turn.who)
        kind = "argus" if turn.who == "ARGUS" else (n or {}).get("kind", "agent")
        one = {"i": i, "who": turn.who.lower(), "kind": kind, "role": (n or {}).get("role"),
               "judge": bool((n or {}).get("judge")), "session": (n or {}).get("session"),
               "round": turn.fields.get("round"), "status": turn.status or None, "at": turn.fields.get("end_at"),
               "text": turn.body, "done": turn.done}
        if turn.done and kind == "agent":
            counted[turn.who] = counted.get(turn.who, 0) + 1
            change = changes.get((turn.who, counted[turn.who]))
            if change:
                found[i] = change
                if not pictures:
                    one["changes"] = _not_the_team(team, change, turndiff.summary(change["before"], change["after"]))
        turns.append(one)
    if pictures:
        return found
    working = [{"who": nid, "session": nodes.get(nid.upper(), {}).get("session"),
                "kind": nodes.get(nid.upper(), {}).get("kind")} for nid in team.get("running", {})]
    return {"turns": turns, "working": working, "status": team.get("status")}


class TeamIO:
    """What the team director does to the world: type into sessions, run the check, ring."""

    def __init__(self, app: FastAPI):
        self.app = app

    def send(self, session: str, text: str) -> None:
        launch.seed(self.app.state.socket, session, text, press_return=True)

    def snapshot(self, folder: str):
        """A picture of the folder's working tree, for what a turn changed (app/turndiff.py)."""
        return turndiff.snapshot(folder)

    def launch(self, team: dict, n: dict, prompt: str) -> None:
        """Start an agent for its first turn: its folder trusted in the agent first (what you would
        answer), and the prompt on its command line, so it runs once the agent is ready whatever it
        asks first. An agent with no such argument (a script, a shell) is started and typed into."""
        sock = self.app.state.socket
        folder = n.get("folder") or team["folder"]
        program = os.path.basename(agentflags.program_of(n["launch"]) or "")
        trust.trust(folder, program)
        line = trust.with_first_prompt(n["launch"], program, prompt)
        launch.start(sock, n["session"], folder, line or n["launch"])
        if line is None:
            launch.wait_until_settled(sock, n["session"])
            launch.seed(sock, n["session"], prompt, press_return=True)
        # Its window, in the team's desk, on every open page.
        said = {"what": "started", "name": n["session"], "launcher": "team",
                # How the team's desk is arranged when its agents arrive (the Team sheet's choice).
                **({"layout": team["spec"]["layout"]} if (team.get("spec") or {}).get("layout") in ("grid", "cols", "rows") else {})}
        if team.get("ws") is not None:
            said["desk_id"] = team["ws"]
            said["desk"] = ""
        loop = getattr(self.app.state, "loop", None)
        req = types.SimpleNamespace(app=self.app)
        if loop is not None:
            loop.call_soon_threadsafe(bells.announce, req, said)
        else:
            bells.announce(req, said)

    def state(self, session: str):
        st = self.app.state.agents.states().get(session)
        return (st["state"], st["since"]) if st else None

    def run_check(self, team: dict, command: str, folder: str, log, exit_file, session=None) -> None:
        """In a tmux session of the team's own, as if typed there: you can watch it, and stop it.
        The exit code goes to a file the director is waiting for."""
        sock = self.app.state.socket
        name = session or team.get("check_session") or f"{team.get('name', 'team')}-check"
        if not tmux.session_exists(sock, name):
            tmux.run(tmux.new_argv(sock, name, folder))
            launch.wait_until_settled(sock, name, timeout=8)
        q = launch.shell_quote
        # The exit code is written from inside the subshell, before the pipe: `$?` after a pipe is
        # `tee`'s, always 0, and PIPESTATUS is bash's alone — under zsh a failing check would pass.
        # And the command in a subshell of its own, so an `exit` in it ends that and not the line.
        #
        # The line is typed into a shell the person may have looked at from a browser or a phone,
        # and that terminal answers tmux's Device Attributes queries — ESC[?1;2c, ESC[>0;276;0c —
        # late, as keys. Readline eats the ESC[? and leaves `1;2c0;276;0c` on the line; a check
        # typed after it read `1;2c0;276;0ccd '…'`, the cd failed, the && skipped everything and
        # the director waited 15 hours for an exit file (2026-10-08). So: the line is emptied
        # first (C-u: readline's, zsh's and fish's "kill to the start", which runs nothing — an
        # Enter would run the junk), it opens with `: ;` so anything that still lands in front is
        # a failed command of its own and the cd runs anyway, and it closes with `; :` so junk
        # landing behind it before the Enter is not glued to the log's name. Only here: the same
        # seed types into Claude's and Codex's boxes, where a C-u would wipe the person's words.
        line = (f": ; cd {q(folder)} && ( ( {command} ) ; echo $? > {q(str(exit_file))} ) 2>&1 | tee {q(str(log))} ; :")
        pane = launch.pane_of(sock, name)
        if pane:
            tmux.run(["tmux", *sock.args(), "send-keys", "-t", pane, "C-u"])
        launch.seed(sock, name, line, press_return=True)
        return name

    def check_running(self, session: str):
        """Is anything running in a check's pane? True, False (the shell is at its prompt, or the
        session is gone), or None when tmux cannot say."""
        panes = tmux.pane_pids(self.app.state.socket)
        if not panes:
            return None
        pids = panes.get(session)
        if not pids:
            return False
        return any(tmux.has_children(pid) for pid in pids)

    def ring(self, why: str, text: str, session) -> None:
        bells.rung(types.SimpleNamespace(app=self.app), why, session=session, text=text)

    def now(self) -> float:
        return time.time()


TEAMS_EVERY = float(os.environ.get("ARGUS_TEAMS_EVERY", "3"))


async def directing_teams(app: FastAPI) -> None:
    """Every few seconds, every team moves on if it can. Nothing to do costs a stat of a file."""
    while True:
        try:
            if app.state.teams.teams:
                await asyncio.to_thread(app.state.teams.tick)
        except Exception:
            pass
        await asyncio.sleep(TEAMS_EVERY)


REGISTER_EVERY = float(os.environ.get("ARGUS_REGISTER_EVERY", "30"))   # the browser tests shorten it


async def keeping_the_register(app: FastAPI) -> None:
    """Every half minute, which agents are running where, and whether the server that held the
    last lot is still the one running. The first reading is the one that matters most: after a
    reboot, Argus is up before anybody has started tmux, and that is when the loss is seen."""
    while True:
        try:
            told = dict(bells.store(types.SimpleNamespace(app=app))["conversations"])
            read_at = time.time()
            answered, server, now, alive = await asyncio.to_thread(
                resume.read_now, app.state.socket, app.state.agents.names, told)
            if answered:
                lost = app.state.resume.observe(server, resume.boot_id(), now, alive, read_at)
                if lost:
                    bells.announce(types.SimpleNamespace(app=app), {"what": "lost", "sessions": lost})
        except Exception:
            pass                                 # the register is a convenience; never a crash
        await asyncio.sleep(REGISTER_EVERY)


async def backing_up(app: FastAPI) -> None:
    """A copy for bringing the agents back elsewhere (backup.py), every `backup.EVERY` seconds into the folders
    chosen in Settings → Backup. Checked each minute, so a folder just chosen is copied into soon."""
    while True:
        try:
            await backup_now(app, due_only=True)
        except Exception:
            pass                                 # a backup that failed says so on its own report
        await asyncio.sleep(60)


async def backup_now(app: FastAPI, due_only: bool = False) -> dict | None:
    path = app.state.backup
    if not path:
        return None
    said = backup.load(path)
    last = said.get("last") or {}
    if not said["places"] or (due_only and time.time() - (last.get("at") or 0) < backup.EVERY):
        return None
    lock = app.state.backup_lock
    if lock.locked():
        return None
    async with lock:
        report = await asyncio.to_thread(
            backup.run, said["places"], Path.home(), app.state.resume.data, path.parent, app.state.notes,
            [app.state.cfg.token])
        said = backup.load(path)                 # the places may have changed meanwhile
        said["last"] = report
        backup.save(path, said)
        return report


def trust_before_start(app: FastAPI, program: str | None, folder: str) -> None:
    """The folder of an agent about to start, trusted in that agent — unless Settings says not to."""
    try:
        _, doc = prefs.load(app.state.prefs)
    except Exception:                          # noqa: BLE001 — unreadable prefs: the default, on
        doc = {}
    if trust.wanted(doc):
        trust.trust(folder, program or "")


@contextlib.asynccontextmanager
async def announcing(app: FastAPI):
    """Announce this machine to a board, if it has been told about one."""
    cfg = app.state.cfg
    # The loop, for work done in threads (the team director) to tell the open pages something.
    app.state.loop = asyncio.get_running_loop()
    sweeper = asyncio.create_task(sweeping_the_journal(app.state.journal))
    drops = asyncio.create_task(sweeping_the_drops(app))
    reminders = asyncio.create_task(reminding(app))
    # Sampling agents with nobody looking is what lets one that stops ring a phone through ntfy
    # with every browser shut. Only when the server is really running (main sets `always`): the
    # tests build apps by the dozen and must not start a watcher for each.
    if app.state.agents.always:
        app.state.agents.wake()
        launch.before_start = lambda program, folder: trust_before_start(app, program, folder)
        registering = asyncio.create_task(keeping_the_register(app))
        directing = asyncio.create_task(directing_teams(app))
        copying = asyncio.create_task(backing_up(app))
    else:
        registering = None
        directing = None
        copying = None
    # The https address beside the http one, when the config asks for it (only for a real server:
    # it needs the config's folder for the certificates).
    if getattr(cfg, "https_listen", "") and getattr(app.state, "config_path", None):
        try:
            await start_https(app)
        except Exception as e:      # never stops the http address coming up
            print(f"https: {e}", file=sys.stderr)
    task = None
    if getattr(cfg, "report_to", None):
        async def mine() -> dict:
            return await overview_of(app)
        task = asyncio.create_task(announce.keep_announcing(cfg, mine, app.state.socket))
    try:
        yield
    finally:
        for one in (sweeper, drops, reminders):
            one.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await one
        for one in (task, registering, directing, copying):
            if one:
                one.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await one
        await stop_https(app)


async def start_https(app: FastAPI) -> dict:
    """Serve the same app in https at `cfg.https_listen`, in this process (app/certs.py): no restart, so
    every open page and terminal carries on. The socket is bound here, so a port already taken is an
    error to report — uvicorn binding it itself would SystemExit the whole server."""
    import socket as _socket
    cfg = app.state.cfg
    running = getattr(app.state, "https_server", None)
    if running:
        return {"on": True, "listen": cfg.https_listen}
    host, port = parse_listen(cfg.https_listen)
    if port == getattr(app.state, "port", None):
        raise ValueError("the https port must differ from the http one")
    made = await asyncio.to_thread(certs.ensure, app.state.config_path, getattr(app.state, "addresses", None))
    config = uvicorn.Config(app, host=host, port=port, log_level="warning", lifespan="off",
                            ssl_certfile=str(made["cert"]), ssl_keyfile=str(made["key"]), timeout_graceful_shutdown=3)
    config.load()
    family = _socket.AF_INET6 if ":" in host else _socket.AF_INET
    sock = _socket.socket(family, _socket.SOCK_STREAM)
    try:
        sock.setsockopt(_socket.SOL_SOCKET, _socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
    except OSError as e:
        sock.close()
        raise ValueError(f"port {port} is not free: {e.strerror}") from e
    server = uvicorn.Server(config)
    app.state.https_server = server
    app.state.https_sock = sock
    app.state.https_task = asyncio.create_task(server.serve(sockets=[sock]))
    for _ in range(50):
        if server.started or app.state.https_task.done():
            break
        await asyncio.sleep(0.1)
    return {"on": True, "listen": cfg.https_listen}


async def stop_https(app: FastAPI) -> None:
    server, task = getattr(app.state, "https_server", None), getattr(app.state, "https_task", None)
    sock = getattr(app.state, "https_sock", None)
    app.state.https_server = app.state.https_task = app.state.https_sock = None
    if server:
        server.should_exit = True
    if task:
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await asyncio.wait_for(task, 10)
    # The listening socket is ours (bound in start_https): uvicorn's shutdown leaves a socket it was handed
    # open, and the port went on accepting connections nobody answered.
    if sock:
        with contextlib.suppress(OSError):
            sock.close()


def create_app(cfg: Config) -> FastAPI:
    app = FastAPI(
        title="Argus",
        version=VERSION,
        summary="Watch your agents run in tmux, and read what they produced.",
        description=ABOUT,
        openapi_tags=TAGS,
        # Under /api like everything else, which is what puts it behind the token: the
        # list of routes of a shell-access server is not a thing to hand out.
        openapi_url="/api/openapi.json",
        docs_url=None,
        redoc_url=None,
        license_info={"name": "MIT", "url": "https://github.com/andreaderuvo/argus/blob/master/LICENSE"},
        contact={"name": "Argus", "url": "https://github.com/andreaderuvo/argus"},
        lifespan=announcing,
    )
    app.state.cfg = cfg
    if getattr(cfg, "minify", False):
        minify.warm(STATIC_DIR)                 # every module minified once, in the background
    # When this process started, so a board can tell "the machine has been up for months"
    # apart from "this Argus came up ten minutes ago". Set here rather than in the lifespan
    # so it is right in tests too, which build the app without ever starting it.
    app.state.started = time.time()
    app.state.jail = Jail(cfg.roots)
    app.state.socket = tmux.Socket.new(cfg.tmux_socket)
    app.state.favourites = getattr(cfg, "favourites_store", None) or Path("/nonexistent")
    # Where process labels are kept; set by main() beside the config. None: labels are read as
    # none and cannot be written, rather than written somewhere nobody chose.
    app.state.labels = None
    # Where Notes are kept: notes_dir, else set by main() beside the config. None: no notes.
    app.state.notes = getattr(cfg, "notes_dir", None)
    # Whether each agent is working or waiting, worked out from tmux and /proc; it samples only
    # while somebody reads it (app/agentstate.py).
    app.state.agents = agentstate.Watch(app.state.socket, [one.command for one in launch.configured(cfg)])
    app.state.agents.on_change = lambda *change: agent_changed(app, *change)
    # The register of agents, for bringing them back after the tmux server is gone (resume.py).
    # In memory here; `main` gives it its file.
    app.state.resume = resume.Ledger(None)
    # Settings → Backup (backup.py): the file of chosen folders, set by main(); None in the tests' apps.
    app.state.backup = None
    app.state.backup_lock = asyncio.Lock()
    # Agents whose hooks are wired on this machine, so they say themselves when they stop. Filled
    # by `main` from the wiring (the tests' apps have none, and so watch every agent the old way).
    app.state.hooked_agents = set()
    # Teams of agents and the director that moves them on (teams.py). In memory here; `main`
    # gives it its file, and the loop runs with the server, browser or not.
    app.state.teams = teams.Director(None, TeamIO(app))
    app.state.proposals = teams.Proposals()
    app.state.todo = getattr(cfg, "todo_store", None) or Path("/nonexistent")
    app.state.bookmarks = getattr(cfg, "bookmarks_store", None) or Path("/nonexistent")
    app.state.prefs = getattr(cfg, "prefs_store", None) or Path("/nonexistent")
    app.state.build = build.read()
    app.state.devices = cfg.devices_store or Path("/nonexistent")
    app.state.sync_store = syncapi.default_store(cfg.devices_store) if cfg.devices_store else Path("/nonexistent/sync-keys.json")
    app.state.computer_store = computers.default_store(cfg.devices_store) if cfg.devices_store else Path("/nonexistent/computer-keys.json")
    app.state.journal = cfg.journal_store
    app.state.lang = Path("/nonexistent")
    app.state.viewers = Path("/nonexistent")
    app.state.themes = Path("/nonexistent")
    app.state.ssh_setups = sshmount.Setups()
    app.state.config_path = None
    app.state.addresses = []

    # Which ports were open, so a restart is not the same as closing every one of them —
    # `allow_proxy` still gates every one of these on every request, so losing *that* on
    # restart is exactly as it should be; this only restores what was already allowed.
    app.state.proxied_store = getattr(cfg, "proxied_store", None) or Path("/nonexistent")
    app.state.proxied = proxy.load(app.state.proxied_store)
    app.state.http = httpx.AsyncClient(timeout=30.0, follow_redirects=False)
    app.state.port = None
    app.state.host = None

    # Readable, stable names for the operations.
    #
    #  FastAPI builds them from the function and the method, and for the proxy — one
    #  function answering seven verbs — it walks a *set*, so the names came out in a
    #  different order on every run and the published copy of the spec never matched the
    #  code. These are derived from the verb and the path, which is both deterministic and
    #  far kinder to anyone generating a client: `getApiTmuxSessions`, not
    #  `sessions_api_tmux_sessions_get`.
    plain = app.openapi

    def described() -> dict:
        schema = plain()
        for path, operations in schema.get("paths", {}).items():
            for verb, operation in operations.items():
                words = [w for w in path.replace("{", "").replace("}", "").split("/") if w]
                operation["operationId"] = verb + "".join(
                    "".join(part.capitalize() for part in word.replace("-", "_").split("_"))
                    for word in words
                )
        return schema

    app.openapi = described

    app.include_router(files.router)
    app.include_router(notes.router)
    app.include_router(proxy.router)
    app.include_router(bells.router)
    app.include_router(asks.router)
    app.include_router(runs.router)
    app.include_router(fsops.router, tags=["Writing"])
    app.include_router(syncapi.router, tags=["Sync"])
    app.include_router(computers.router)
    app.include_router(paths.router, tags=["Prompts"])
    app.include_router(term.router, tags=["Sessions"])

    @app.get("/api/tmux/sessions", tags=["Sessions"], summary="Every tmux session on this server")
    async def sessions(request: Request) -> list[dict]:
        try:
            out = await asyncio.to_thread(tmux.list_sessions, request.app.state.socket)
        except tmux.TmuxError as e:
            raise ApiError(502, str(e)) from e
        # What each session actually costs, in RAM — one `list-panes` and one `ps`, both
        # already paid for the whole server at once, so a screen with forty sessions on it
        # is not forty extra readings. Best effort: a session list should never fail because
        # this half of it could not be worked out.
        try:
            panes = await asyncio.to_thread(tmux.pane_pids, request.app.state.socket)
            ram = await asyncio.to_thread(system.session_ram, panes) if panes else {}
        except Exception:
            ram = {}
        for one in out:
            rss = ram.get(one["name"])
            if rss:
                one["ram"] = rss
        # And whether the agent in it is working or waiting for you — absent for a session with
        # no agent in it. Best effort, like the RAM.
        try:
            for name, st in (await agent_states(request)).items():
                for one in out:
                    if one["name"] == name:
                        one.update(agent=st["agent"], state=st["state"], state_since=st["since"])
        except Exception:
            pass
        return out

    async def stale_agents(request: Request) -> dict[str, str]:
        """{session: agent} still running an agent older than the one installed (agentupdate.stale), read at
        most every 30 s: the states are asked every 3."""
        cache = request.app.state.__dict__.setdefault("stale_agents", [0.0, {}])
        if time.monotonic() - cache[0] > 30:
            state = request.app.state
            try:
                cache[1] = await asyncio.to_thread(lambda: agentupdate.stale(tmux.pane_pids(state.socket), procs.table()))
            except Exception:
                cache[1] = {}
            cache[0] = time.monotonic()
        return cache[1]

    @app.get("/api/tmux/states", tags=["Sessions"], summary="Which agents are working and which are waiting for you")
    async def tmux_states(request: Request) -> dict:
        """`{states: {session: {agent, state, since}}}` for every session with an agent in it.

        Worked out, not declared: an agent is `working` while its pane keeps drawing (its
        spinner) and `waiting` once it has stopped — answered, or asking. Nothing to install in
        the agent. Cheap to call often — the browser does every few seconds while it is looking,
        and that is also what keeps the sampler awake (app/agentstate.py)."""
        try:
            states = await agent_states(request)
        except Exception:
            return {"states": {}}
        # The plugin each session said it runs, and whether that is older than the one offered:
        # an updated plugin reaches a running session only when it reloads (Claude) or restarts.
        offered = pluginstate.repo_version()
        kept = bells.store(request)
        # What runs now, read off the processes, over what the hook last said: the window's mark stayed
        # on the old version after a /reload-plugins until the session's next prompt (2026-11-10).
        seen = {**kept.get("plugins", {}), **await loaded_plugins(request)}
        for name, st in states.items():
            # An agent of a quiet team waiting between turns is not waiting for you: counted as
            # seen, so neither the amber nor "Got it, all" asks about it — unless it rang for a
            # permission, which is still open.
            team = bells.quiet_team(request.app, name)
            if team:
                st["team"] = team
                if st.get("state") == "waiting" and name not in kept.get("open", {}):
                    st["seen"] = True
            if seen.get(name):
                st["plugin"] = seen[name]
                st["plugin_old"] = pluginstate.older(seen[name], offered)
        # Which model and effort each agent session is on, from its own transcript (agentlook.py) — for the
        # window's title bar: "which agent, which model, which effort, at a glance" (2026-11-19).
        seen_sessions = request.app.state.resume.data.get("sessions", {})
        # Before its first message an agent has written no transcript: the model its status line says (the pane's
        # @argus_model, argus-where) stands in, so a new session is not the one window without it (2026-11-23).
        # Read at most every 10 s: one list-panes for the whole server.
        cache = request.app.state.__dict__.setdefault("declared_models", [0.0, {}])
        if time.monotonic() - cache[0] > 10:
            try:
                cache[1] = await asyncio.to_thread(tmux.declared, request.app.state.socket)
            except Exception:
                cache[1] = {}
            cache[0] = time.monotonic()
        for name, st in states.items():
            said = agentlook.look(seen_sessions.get(name))
            if said.get("model"):
                st["model"] = agentlook.pretty(said["model"])
            elif (cache[1].get(name) or {}).get("model"):
                st["model"] = cache[1][name]["model"]
            if said.get("effort"):
                st["effort"] = said["effort"]
        # Sessions whose agent started before the version installed now: they run the old one until restarted.
        for name, agent in (await stale_agents(request)).items():
            if name in states:
                st = states[name]
                st["cli_old"] = True
                st["cli_name"] = agentupdate.AGENTS.get(agent, {}).get("name", agent)
        return {"states": states, "plugin_offered": offered, "needs": needs.count(request.app, states)}

    @app.get("/api/needs", tags=["Notifications"], summary="Everything waiting on you now, in one list")
    async def needs_you(request: Request) -> dict:
        """`{items: [...]}`: open questions and requests (`ask`), teams stopped for you (`team`),
        agents waiting and not yet seen (`waiting`), teams proposed (`proposal`), to-dos rung or
        late (`todo`) — in that order, the longest waiting first within each. What is open now;
        what already happened is `/api/since`. Answering an item anywhere takes it off."""
        try:
            states = await agent_states(request)
        except Exception:
            states = {}
        return {"items": await asyncio.to_thread(needs.gather, request.app, states)}

    @app.get("/api/plugin", tags=["Agents"], summary="The Argus plugin in each agent: installed, which version")
    async def plugin_state(request: Request) -> dict:
        """`{version, agents: [{agent, name, present, installed, outdated}], reload: [sessions], behind:
        [{session, agent, version, at_prompt}]}` — `reload` is the Claude sessions sitting at their
        prompt that would take a newer plugin with `/reload-plugins` (see POST /api/plugin/reload);
        `behind`, every session known to run an older plugin than the one offered."""
        found = await asyncio.to_thread(launch.versions, ["claude", "codex"])
        said = await asyncio.to_thread(pluginstate.state, Path.home(),
                                       {k: bool(v) for k, v in found.items()})
        said["reload"] = at_prompt(request, "claude")
        # The sessions still running an older plugin than the one offered: an update reaches a
        # running session only when it reloads (Claude, /reload-plugins) or restarts (Codex) —
        # "Update" alone left them all on the old one, with nothing on screen saying so.
        offered = said.get("version") or pluginstate.repo_version()
        # What runs now, read off the processes, over what the hook last said (it lags a reload).
        seen = {**bells.store(request).get("plugins", {}), **await loaded_plugins(request)}
        try:
            states = await agent_states(request)
        except Exception:
            states = {}
        said["behind"] = sorted(({"session": s, "agent": st.get("agent"), "version": seen[s],
                                  "at_prompt": s in said["reload"]}
                                 for s, st in states.items()
                                 if seen.get(s) and pluginstate.older(seen[s], offered)), key=lambda x: x["session"])
        return said

    @app.post("/api/plugin/seen", tags=["Agents"], summary="A session says which plugin version it runs")
    async def plugin_seen(request: Request, body: dict) -> dict:
        """`{session, version}` — sent by the plugin's SessionStart hook (argus-check), so a session
        is known before its first turn."""
        session = str(body.get("session") or "").strip()
        if session and body.get("version"):
            bells.plugin_seen(request, session, str(body["version"]))
        return {"ok": True}

    @app.get("/api/plugin/version", tags=["Agents"], summary="The plugin version this copy offers")
    async def plugin_version() -> dict:
        """What `argus-check` asks at the start of every agent session: cheap, no shell, no agent."""
        return {"version": pluginstate.repo_version()}

    @app.post("/api/plugin", tags=["Agents"], summary="Install or update the Argus plugin in one agent")
    async def plugin_install(request: Request, body: dict) -> dict:
        """`{agent: claude|codex, action: install|update}`. Runs the agent's own plugin commands in a
        login shell, with this checkout as the marketplace when it has none. Changes the agent's
        configuration, so it is a press in Settings, never something done on its own."""
        agent = str(body.get("agent") or "")
        if agent not in ("claude", "codex"):
            raise ApiError(400, "agent is claude or codex")
        said = await asyncio.to_thread(pluginstate.run, agent, Path.home(), str(body.get("action") or "install"))
        if not said["ok"]:
            raise ApiError(502, "\n\n".join(said["said"]))
        return {**said, "state": await plugin_state(request)}

    @app.post("/api/plugin/reload", tags=["Agents"], summary="Type /reload-plugins into the Claude sessions at their prompt")
    async def plugin_reload(request: Request) -> dict:
        """Only into a Claude whose last word was 'done' — at its prompt, nothing half-typed by us,
        no permission question open (an Enter there would answer it). The others are left alone and
        listed; they take the plugin when they next start, or by hand."""
        done, left = [], []
        sessions = at_prompt(request, "claude")
        # `{sessions: [...]}` narrows it to those (a window's own "reload" button); still only
        # the ones at their prompt.
        body = {}
        try:
            body = await request.json()
        except Exception:
            pass
        if isinstance(body, dict) and body.get("sessions"):
            wanted = {str(s) for s in body["sessions"]}
            sessions = [s for s in sessions if s in wanted]
        for session in sessions:
            try:
                # Typed, not pasted: a slash command is a command when it is keys at the prompt.
                sock = request.app.state.socket
                await asyncio.to_thread(tmux.run, ["tmux", *sock.args(), "send-keys", "-t", f"={session}:", "-l", "/reload-plugins"])
                await asyncio.sleep(0.3)
                await asyncio.to_thread(tmux.run, ["tmux", *sock.args(), "send-keys", "-t", f"={session}:", "Enter"])
                done.append(session)
            except Exception:                              # noqa: BLE001 — say which, carry on
                left.append(session)
        others = [s for s, st in request.app.state.agents.states().items()
                  if st.get("agent") == "claude" and s not in sessions]
        return {"reloaded": done, "failed": left, "not_now": sorted(others)}

    @app.get("/api/teams/packs", tags=["Teams"], summary="The example team packs this copy ships")
    async def example_team_packs() -> dict:
        """examples/team-packs/: offered in the team sheet, taken in only when you press one."""
        return {"packs": await asyncio.to_thread(teams.example_packs)}

    @app.post("/api/teams/pack", tags=["Teams"], summary="Check a team pack before taking it in")
    async def check_team_pack(body: dict) -> dict:
        """A team pack (roles and models in one file) read and judged: what can be taken in, and
        what is refused with the reason. Nothing is stored — the page puts what passed into your
        own preferences, beside what you made yourself."""
        try:
            return teams.read_pack(body)
        except ValueError as e:
            raise ApiError(400, str(e)) from e

    @app.get("/api/teams", tags=["Teams"], summary="The teams of agents, and what each is doing")
    async def teams_list(request: Request) -> dict:
        return {"teams": request.app.state.teams.public(), "templates": teams.TEMPLATES,
                "roles": sorted(teams.DUTIES), "conditions": list(teams.WHEN),
                "proposals": await asyncio.to_thread(request.app.state.proposals.live),
                "requests": consent.waiting(request.app)}

    @app.delete("/api/teams/proposals", tags=["Teams"], summary="Dismiss a team an agent proposed")
    async def teams_dismiss(request: Request, folder: str) -> Response:
        """Off the list; its team.yaml stays in the folder (Team still offers it there)."""
        request.app.state.proposals.drop(folder)
        return Response(status_code=204)

    @app.get("/api/teams/suggest", tags=["Teams"], summary="What a goal and a folder suggest for a team")
    async def teams_suggest(request: Request, path: str = "", goal: str = "") -> dict:
        """The template a goal reads like, the checks a folder offers (looked for, never run), and
        `place`: whether the folder is there, will be made, or is outside what Argus serves —
        said under the folder box while you type, instead of as a refusal at Start."""
        from .safepath import Denied, NotFound
        spot = {"state": "none"}
        folder = ""
        if path.strip():
            try:
                folder = str(request.app.state.jail.resolve(path))
                spot = {"state": "exists", "path": folder}
            except NotFound:
                spot = {"state": "new", "path": os.path.expanduser(path)}
            except (Denied, Exception):
                spot = {"state": "outside", "roots": [str(r) for r in request.app.state.cfg.roots]}
        top = await asyncio.to_thread(gitwork.top_of, folder) if folder else None
        # The team the project keeps for itself, if it has one: team.yaml in the folder, or at the
        # top of its repository.
        kept = None
        for place in dict.fromkeys(x for x in (folder, str(top) if top else "") if x):
            kept = await asyncio.to_thread(teams.team_file, place)
            if kept:
                break
        return {"template": teams.suggest_template(goal),
                "checks": await asyncio.to_thread(teams.suggest_check, str(top or folder)) if folder else [],
                "repository": str(top) if top else None,
                "team_file": kept, "place": spot}

    @app.get("/api/teams/task", tags=["Teams"], summary="An agent's task in its team, structured")
    async def team_task(request: Request, session: str) -> dict:
        """What the MCP tool `team_task` answers: for the agent in this tmux session — its team, goal,
        role, duty, round, folder, whether it is its turn, what the steps before it said last, the
        last check, and how to finish. `{none: true}` when no team has an agent there."""
        return await asyncio.to_thread(request.app.state.teams.task, session)

    @app.post("/api/teams/done", tags=["Teams"], summary="An agent reports its turn")
    async def team_done(request: Request, body: dict) -> dict:
        """`{session, summary, status?, details?}` — the MCP tool `team_done` and `argus-say turn`.
        Checked (a judge must say OK, REDO, DONE or BLOCKED; only on its turn; once per turn), then
        written into the team's log by Argus as the canonical turn, which the director reads."""
        try:
            return await asyncio.to_thread(request.app.state.teams.done, str(body.get("session") or ""),
                                           str(body.get("summary") or ""), str(body.get("status") or ""),
                                           str(body.get("details") or ""))
        except ValueError as e:
            raise ApiError(409, str(e)) from e

    @app.get("/api/teams/expecting", tags=["Teams"], summary="Is this agent stopping before reporting its turn?")
    async def team_expecting(request: Request, session: str) -> dict:
        """For the plugin's Stop guard: `{expecting, reason}` — true while the agent in this session has
        a turn it has not reported, at most twice per turn."""
        return await asyncio.to_thread(request.app.state.teams.expecting, session)

    @app.post("/api/teams/yaml", tags=["Teams"], summary="Read a team written as YAML")
    async def teams_from_yaml(body: dict) -> dict:
        """`{text}` → `{name, graph, gate?, rounds?, goal?}`, or 400 saying which line is wrong.
        `{graph, name}` the other way → `{text}`, a team file to keep in the project."""
        try:
            if "graph" in body:
                return {"text": teams.to_yaml(body["graph"], str(body.get("name") or ""))}
            text = str(body.get("text") or "")
            said = teams.from_yaml(text)
            return {**said, "warnings": teammermaid.warnings(said["graph"], teammermaid._yaml_doc(text))}
        except (ValueError, KeyError, TypeError) as e:
            if body.get("preview"):
                return {"error": str(e)}
            raise ApiError(400, str(e)) from e

    @app.get("/api/agent/actions", tags=["Agents"], summary="What an agent may ask the person to have done")
    async def agent_actions(request: Request) -> dict:
        """The actions an agent's key cannot take but may *request* (`POST /api/agent/request`):
        each put to the person as Do it / No, unless they let it through (Settings → Agents, or
        `agents_without_asking`). `danger`: deletes files, ends work or lets agents loose."""
        free = consent.without_asking(request.app)
        return {"actions": [{"action": k, "what": v, "asks": k not in free, "danger": k in consent.DANGEROUS,
                             "always": k in consent.ALWAYS_FREE}
                            for k, v in consent.ACTIONS.items()]}

    @app.post("/api/agent/request", tags=["Agents"], summary="Ask the person to have something done, and do it on their OK")
    async def agent_request(request: Request, body: dict) -> dict:
        """`{action, args, why?, session?, wait?}` → `{id, state: asked|doing|done|refused|failed|
        unanswered, text, result?, error?}`. The action is checked and put into words first (400 if
        it cannot be done as asked); the person gets Do it / No; on Do it Argus does it through its
        own routes with the full key. `wait` holds up to 300 s for the outcome; come back with GET."""
        return await consent.request(request, body)

    @app.get("/api/agent/request/{ident}", tags=["Agents"], summary="The outcome of a request")
    async def agent_request_status(request: Request, ident: str, wait: float = 0) -> dict:
        return await consent.status(request, ident, wait)

    @app.get("/argus-ca.crt", include_in_schema=False)
    async def argus_ca(request: Request) -> Response:
        """The public certificate of this Argus's own authority (app/certs.py), to install on a device so that
        its https address is trusted. Public on purpose: a certificate is public, and a device must fetch it
        before it trusts anything; the authority's key never leaves the server."""
        path = getattr(request.app.state, "config_path", None)
        found = certs.paths(path)["ca_cert"] if path else None
        if not found or not found.is_file():
            raise ApiError(404, "no authority yet: turn on https in Settings → Microphone and https")
        return Response(found.read_bytes(), media_type="application/x-x509-ca-cert",
                        headers={"content-disposition": 'attachment; filename="argus-ca.crt"', "cache-control": "no-cache"})

    @app.get("/api/https", tags=["Setup"], summary="The https address beside the http one")
    async def https_state(request: Request) -> dict:
        """`on`, `listen`, `port`, `running`, and — once made — the authority's `fingerprint` (to check the
        file a device installs) and the `names` the certificate holds."""
        state = request.app.state
        cfg = state.cfg
        out = {"on": bool(cfg.https_listen), "listen": cfg.https_listen, "running": bool(getattr(state, "https_server", None)),
               "port": parse_listen(cfg.https_listen)[1] if cfg.https_listen else None, "main_tls": bool(cfg.tls()),
               "fingerprint": None, "names": []}
        path = getattr(state, "config_path", None)
        if path:
            p = certs.paths(path)
            if p["ca_cert"].is_file():
                out["fingerprint"] = await asyncio.to_thread(certs.ca_fingerprint, p["ca_cert"])
            if p["names"].is_file():
                out["names"] = json.loads(p["names"].read_text())
        return out

    @app.post("/api/https", tags=["Setup"], summary="Turn the https address on or off")
    async def https_switch(request: Request, body: dict) -> dict:
        """`{on: true, port?: 8443}` makes the authority and the certificate if needed, writes `https_listen`
        in the config and starts serving at once; `{on: false}` stops it and clears the line. The http
        address is never touched."""
        state = request.app.state
        cfg = state.cfg
        path = getattr(state, "config_path", None)
        if not path:
            raise ApiError(409, "this Argus was started without a config file to keep it in")
        if cfg.tls():
            raise ApiError(409, "this Argus is already https on its own address")
        if body.get("on"):
            port = int(body.get("port") or 8443)
            if not 1 <= port <= 65535 or port == state.port:
                raise ApiError(400, "pick another port")
            host = parse_listen(cfg.listen)[0]
            await stop_https(request.app)
            cfg.set_in_file(path, "https_listen", f"{host}:{port}")
            try:
                await start_https(request.app)
            except (ValueError, OSError) as e:
                cfg.set_in_file(path, "https_listen", "")
                raise ApiError(409, str(e)) from e
        else:
            await stop_https(request.app)
            cfg.set_in_file(path, "https_listen", "")
        return await https_state(request)

    @app.get("/team.schema.json", include_in_schema=False)
    async def team_schema() -> Response:
        """The JSON Schema of a team file, for an editor to check team.yaml as it is typed (also on
        the project's site). Public, like the page itself: it holds no secret."""
        return Response(teams.SCHEMA_FILE.read_text(), media_type="application/schema+json")

    @app.get("/api/teams/ready", tags=["Teams"], summary="Is this machine ready for these agents in a team?")
    async def teams_ready(request: Request, launchers: str = "") -> dict:
        """`?launchers=Claude Code,Codex` → `{launchers: [{name, agent, notes: [{level: warn|info, text,
        fix?}]}]}`: what each would be missing in a team — the plugin, Codex asking before the team
        tools, Codex's hooks never heard — said before Start (app/readiness.py)."""
        wanted = [n.strip() for n in launchers.split(",") if n.strip()]
        rows = [r for r in await asyncio.to_thread(launch.describe, request.app.state.cfg, True) if r["name"] in wanted]
        try:
            states = await agent_states(request)
        except Exception:
            states = {}
        told = set(getattr(request.app.state.agents, "told", set()) or set())
        heard = set(bells.store(request).get("plugins", {})) | told
        codex_heard = any(states.get(s, {}).get("agent") == "codex" for s in heard)
        return {"launchers": await asyncio.to_thread(readiness.check, Path.home(), rows, codex_heard)}

    @app.post("/api/teams/ready/fix", tags=["Teams"], summary="Fix what a team would be missing")
    async def teams_ready_fix(request: Request, body: dict) -> dict:
        """`{fix: "codex-team-tools"}` lets Codex run team_task and team_done without asking (a copy of
        its config is kept); `{fix: "plugin:claude"|"plugin:codex"}` installs or updates the plugin."""
        fix = str(body.get("fix") or "")
        if fix == "codex-team-tools":
            return {"changed": await asyncio.to_thread(readiness.allow_codex_team_tools, Path.home())}
        if fix in ("plugin:claude", "plugin:codex"):
            agent = fix.split(":")[1]
            got = next(a for a in pluginstate.state(Path.home(), {})["agents"] if a["agent"] == agent)
            said = await asyncio.to_thread(pluginstate.run, agent, Path.home(), "update" if got["installed"] else "install")
            if not said["ok"]:
                raise ApiError(502, "\n\n".join(said["said"]))
            return {"changed": [agent]}
        raise ApiError(400, "fix is codex-team-tools, plugin:claude or plugin:codex")

    @app.post("/api/teams/lint", tags=["Teams"], summary="Every problem in a team file, on its line")
    async def teams_lint(body: dict) -> dict:
        """`{text, format?, base?}` → `{format, ok, problems, where, graph?, name?, goal?, gate?,
        rounds?, permissions?, summary?}`. Each problem: `{line, col, end_line, end_col, level:
        error|warning, message, fix?}` — lines 1-based, columns 0-based; a fix is a range and the
        text to put there. `where` is each step's line. Always 200: what the editor asks while you
        type (app/teamlint.py)."""
        base = body.get("base") if isinstance(body.get("base"), dict) else None
        return await asyncio.to_thread(teamlint.lint, str(body.get("text") or ""), body.get("format"), base)

    @app.post("/api/teams/convert", tags=["Teams"], summary="A team from Mermaid to YAML, or back, losing nothing")
    async def teams_convert(body: dict) -> dict:
        """`{text, to: yaml|mermaid, base?}` → `{text}`. `base` is the YAML being edited: what a
        flowchart cannot say — duties, worktrees, gate, rounds, permissions, reset — is kept from it.
        `{graph, to, base?, name?}` instead: a graph from the drawing canvas, written as text, with
        name, goal, gate, rounds, permissions and reset kept from `base`.
        400 when `text` is not a team (`{error}` with `preview`)."""
        try:
            if isinstance(body.get("graph"), dict):
                # From the drawing canvas: a graph, maybe a draft, written as text around `base`.
                return {"text": await asyncio.to_thread(teamlint.from_graph, body["graph"], str(body.get("to") or "yaml"),
                                                        str(body.get("base") or ""), str(body.get("name") or ""))}
            return {"text": await asyncio.to_thread(teamlint.convert, str(body.get("text") or ""), str(body.get("to") or ""),
                                                    str(body.get("base") or ""))}
        except (ValueError, KeyError, TypeError) as e:
            if body.get("preview"):
                return {"error": str(e)}
            raise ApiError(400, str(e)) from e

    @app.get("/api/teams/vocab", tags=["Teams"], summary="What a team file may say, for completion")
    async def teams_vocab() -> dict:
        """`{top, step, reset, values, roles, conditions, when}` — keys with a line each, the values
        each key takes, the roles and which conditions each kind of step can give. From the schema."""
        return teamlint.vocab()

    @app.post("/api/teams/check", tags=["Teams"], summary="Check a team written as text, Mermaid or YAML")
    async def teams_check(body: dict) -> dict:
        """`{text}` → `{ok: true, format, name, goal?, summary, warnings, graph}`, or `{ok: false, error}` naming
        the line. Always 200: it is the question an agent asks while writing, and "not yet" is an
        answer, not a failure. Starts nothing."""
        try:
            said = teammermaid.read_team(str(body.get("text") or ""))
        except (ValueError, KeyError, TypeError) as e:
            return {"ok": False, "error": str(e), "problems": teamlint.lint(str(body.get("text") or ""))["problems"]}
        return {"ok": True, **said, "summary": teammermaid.describe(said),
                "problems": teamlint.lint(str(body.get("text") or ""))["problems"]}

    @app.post("/api/teams/save", tags=["Teams"], summary="Keep a team as the folder's team.yaml")
    async def teams_save(request: Request, body: dict) -> dict:
        """`{text, folder, replace?}`: the team (Mermaid or YAML) written as `<folder>/team.yaml`.
        A team.yaml already there is the base — its duties, worktrees, gate, rounds, permissions
        and reset are kept — and is replaced only with `replace: true`; without it the answer is
        200 `{exists: true, file}`, for the page to ask. `--allow-write`, a folder inside the roots."""
        state = request.app.state
        if not state.cfg.allow_write:
            raise ApiError(403, "this Argus is read-only (--allow-write): it cannot write a team file")
        raw = str(body.get("folder") or "").strip()
        try:
            folder = await asyncio.to_thread(state.jail.resolve, raw)
        except PathError:
            raise ApiError(403, f"{raw}: not a folder inside the ones Argus serves") from None
        if not folder.is_dir():
            raise ApiError(400, f"{folder} is not a folder")
        path = folder / "team.yaml"
        if os.path.lexists(path):
            try:
                path = await asyncio.to_thread(state.jail.resolve, str(path))     # a link out of the roots: no
            except PathError:
                raise ApiError(403, f"{path} leads outside the folders Argus serves") from None
        old = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
        if old and not body.get("replace"):
            return {"exists": True, "file": str(path)}
        try:
            text = await asyncio.to_thread(teamlint.convert, str(body.get("text") or ""), "yaml", old)
        except ValueError as e:
            raise ApiError(400, str(e)) from e
        await asyncio.to_thread(path.write_text, text, encoding="utf-8")
        return {"saved": True, "file": str(path), "kept": bool(old)}

    @app.post("/api/teams/propose", tags=["Teams"], summary="Propose a team: written into a folder, for you to start")
    async def teams_propose(request: Request, body: dict) -> dict:
        """`{text, folder, session?}`: the team (Mermaid or YAML) is checked, written as
        `<folder>/team.yaml` and a bell rings — tapped, it opens Team on that folder with the
        team chosen. Starting it is left to the person. 400 when the text is not a team, 409 when
        the folder holds a team.yaml of the person's own; `--allow-write` and an existing folder
        inside the roots."""
        state = request.app.state
        if not state.cfg.allow_write:
            raise ApiError(403, "this Argus is read-only (--allow-write): it cannot write a team into a folder")
        raw = str(body.get("folder") or "").strip()
        if not raw:
            raise ApiError(400, "say which folder the team is for")
        try:
            folder = await asyncio.to_thread(state.jail.resolve, raw)
        except PathError:
            raise ApiError(403, f"{raw}: not a folder inside the ones Argus serves") from None
        if not folder.is_dir():
            raise ApiError(400, f"{folder} is not a folder")
        session = str(body.get("session") or "").strip()
        try:
            teammermaid.read_team(str(body.get("text") or ""))
        except (ValueError, KeyError, TypeError) as e:
            raise ApiError(400, str(e)) from e
        try:
            said = await asyncio.to_thread(teams.propose, folder, str(body.get("text") or ""), session)
        except ValueError as e:
            raise ApiError(409, str(e)) from e
        request.app.state.proposals.add(str(folder), said, session, time.time())
        bells.rung(request, "asking", session=session or None,
                   text=f"proposes a team: {said['name']} — {said['summary']}",
                   team_proposal={"folder": str(folder), "name": said["name"], "file": said["file"]})
        return {"proposed": True, "folder": str(folder), "file": said["file"], "name": said["name"], "summary": said["summary"]}

    @app.post("/api/teams/mermaid", tags=["Teams"], summary="Read a team drawn as a Mermaid flowchart")
    async def teams_from_mermaid(body: dict) -> dict:
        """`{text, base?, preview?}` → `{graph}`, or 400 naming the line (`{error}` with `preview`). `base` is the team being edited: what a
        flowchart cannot say (a step's duty, worktree, reads) is kept from it. `{graph}` the other way
        → `{text}`, the flowchart to start editing from (teammermaid.py has the subset understood)."""
        try:
            if "graph" in body:
                return {"text": teammermaid.to_mermaid(body["graph"])}
            base = body.get("base") if isinstance(body.get("base"), dict) else None
            text = str(body.get("text") or "")
            graph = teammermaid.from_mermaid(text, base)
            meta = teammermaid.meta_of(text)
            return {"graph": graph, "warnings": teammermaid.warnings(graph),
                    **({"goal": meta["goal"]} if meta.get("goal") else {}), **({"name": meta["name"]} if meta.get("name") else {})}
        except (ValueError, KeyError, TypeError) as e:
            # While typing (`preview`), a half-written line is the normal state, not a failed request.
            if body.get("preview"):
                return {"error": str(e)}
            raise ApiError(400, str(e)) from e

    @app.post("/api/teams", tags=["Teams"], summary="Start a team of agents on a goal")
    async def teams_create(request: Request, body: dict) -> dict:
        """`{name, goal, template, graph?, path, agents: {node: {launcher, options, worktree}}, check, checks: {node: command}, gate, max_rounds, ws}`.

        A team from a template, or from a `graph` of your own (`{nodes, edges, start}`, see
        teams.py). Every agent starts in a session of its own (`<name>-<node>`) — only launchers
        named in the config, with options by name, exactly like New session — and in a git
        worktree of its own when it asks for one; every check gets its session, where it will run.
        A check is a command line typed into that session: what the terminal could already do,
        which is why this is not open to an agent's key."""
        state = request.app.state
        if not state.cfg.allow_write:
            raise ApiError(403, "a team writes its log into the project — start Argus with --allow-write")
        template = str(body.get("template") or "custom")
        if body.get("graph"):
            graph = body["graph"]
        elif template in teams.TEMPLATES:
            graph = teams.TEMPLATES[template]["graph"]
        else:
            raise ApiError(400, f"template is one of {', '.join(teams.TEMPLATES)}, or give a graph")
        try:
            graph = teams.check_graph(json.loads(json.dumps(graph)))
        except (ValueError, TypeError) as e:
            raise ApiError(400, str(e)) from e
        # A folder that is not there yet is made — inside the roots only (the jail answers NotFound
        # for a missing path inside them, Denied outside): "a new folder for this team" is the
        # ordinary way to start one, and refusing it sent people off to make it by hand.
        raw = str(body.get("path", "")).strip()
        if not raw:
            raise ApiError(400, "choose the folder the team works in — it is made if it does not exist")
        from .safepath import NotFound
        try:
            folder = request.app.state.jail.resolve(raw)
        except NotFound:
            made = Path(os.path.expanduser(raw))
            await asyncio.to_thread(made.mkdir, parents=True, exist_ok=True)
            folder = under_roots(request, str(made))
        except Exception:
            folder = under_roots(request, raw)
        if not folder.is_dir():
            raise ApiError(400, f"{folder} is not a folder")
        try:
            wanted = str(body.get("name") or teams.TEMPLATES.get(template, {}).get("label", "Team"))
            base = re.sub(r"[^A-Za-z0-9_-]+", "-", wanted).strip("-")[:24].strip("-") or "Team"
            # A name another team already has gets a number: two teams called "Team" shared
            # their session names (Team-analyst…) and stepped on each other (2026-10-07).
            taken = {t.get("name") for t in state.teams.teams.values()}
            if base in taken:
                base = next(f"{base}-{i}" for i in range(2, 100) if f"{base}-{i}" not in taken)
            base = tmux.check_name(base)
        except tmux.BadName as e:
            raise ApiError(400, str(e)) from e

        agents_spec = body.get("agents") or {}
        commands = {k: str(v) for k, v in (body.get("checks") or {}).items()}
        default_check = str(body.get("check") or "").strip() or None
        plans = []
        for n in graph["nodes"]:
            if n["kind"] not in ("agent", "check"):
                continue
            session = f"{base}-{n['id']}"
            if await asyncio.to_thread(tmux.session_exists, state.socket, session):
                raise ApiError(409, f"a session called {session} is already there — give the team another name")
            if n["kind"] == "check":
                if not (commands.get(n["id"]) or n.get("command") or default_check):
                    raise ApiError(400, f"{n['id']}: a check needs its command")
                continue
            spec = agents_spec.get(n["id"]) or {}
            chosen = launch.named(state.cfg, str(spec.get("launcher", "")))
            if not chosen or not chosen.command.strip():
                raise ApiError(400, f"{n['id']}: choose an agent from your launchers")
            command = chosen.command
            if spec.get("options"):
                program = agentflags.program_of(chosen.command) or ""
                version = (await asyncio.to_thread(launch.versions, [program])).get(program, "") if program else ""
                text = await asyncio.to_thread(agentflags.help_of, program, version) if program else ""
                try:
                    flags = agentflags.flags_for(chosen.command, text, spec["options"])
                except ValueError as e:
                    raise ApiError(400, f"{n['id']}: {e}") from e
                if flags:
                    command = " ".join([chosen.command.rstrip(), *(launch.shell_quote(f) for f in flags)])
            plans.append((n["id"], session, command, bool(spec.get("worktree", n.get("worktree")))))
        if too_fast("start", STARTS_A_MINUTE):
            raise ApiError(429, "too many launches in a minute — nothing was started")

        # A worktree for every agent that asks for one: two executors trying two ideas must not
        # edit one checkout.
        folders: dict[str, str] = {}
        if any(w for *_x, w in plans):
            top = await asyncio.to_thread(gitwork.top_of, folder)
            if not top:
                raise ApiError(400, f"{folder} is not in a git repository — a worktree needs one")
            for nid, _s, _c, wants in plans:
                if not wants:
                    continue
                branch = launch.check_branch(f"team/{base}-{nid}")
                target = gitwork.suggested_path(top, branch.replace("/", "-"))
                try:
                    state.jail.resolve(str(target.parent))
                    made = await asyncio.to_thread(gitwork.add, top, target, branch)
                except PathError:
                    raise ApiError(403, f"{target} would be outside the configured roots") from None
                except gitwork.GitError as e:
                    raise ApiError(409, str(e)) from e
                folders[nid] = made["path"]
        # No agent is started here: each starts when its turn first comes, with that prompt on its
        # command line (TeamIO.launch) — not typed into a session that may be asking a question.
        sessions: dict[str, str] = {}
        for nid, _session, _command, _w in plans:
            folders.setdefault(nid, str(folder))
        filled = teams.fill_graph(graph, base, folders, commands, default_check)
        for n in filled["nodes"]:
            for nid, _session, command, _w in plans:
                if n["id"] == nid:
                    n["launch"] = command
        # Every check's session now, so its window opens with the others, where the check will run.
        for n in filled["nodes"]:
            if n["kind"] == "check" and not await asyncio.to_thread(tmux.session_exists, state.socket, n["session"]):
                of = next((m for m in filled["nodes"] if m["id"] == n.get("of")), {})
                await asyncio.to_thread(tmux.run, tmux.new_argv(state.socket, n["session"], of.get("folder") or str(folder)))
                sessions[n["id"]] = n["session"]
        try:
            spec = {k: body.get(k) for k in ("name", "template", "path", "agents", "check", "checks", "gate",
                                              "max_rounds", "ws", "file", "layout", "quiet_agents") if body.get(k) is not None}
            spec["graph"] = graph
            wanted_id = str(body.get("id") or "")
            if wanted_id and not re.fullmatch(r"[0-9a-f]{8}", wanted_id):
                raise ValueError("id is a team's own id (8 hex digits) — given only by a restart")
            team = await asyncio.to_thread(lambda: state.teams.create(
                name=base, goal=str(body.get("goal", "")), folder=str(folder), graph=filled,
                template=template, gate=str(body.get("gate") or "ask"),
                max_rounds=int(body.get("max_rounds") or 10), ws=body.get("ws"),
                team_id=wanted_id or None, spec=spec))
        except ValueError as e:
            raise ApiError(400, str(e)) from e
        # The agents that started with it (the first steps), beside the checks.
        for n in filled["nodes"]:
            if n.get("launch") and n["id"] in team.get("launched", []):
                sessions[n["id"]] = n["session"]
        # The desk the team is in starts where the team works: its browsers land in the team's
        # folder, a session made there starts in it. Only a desk with no folder of its own, unless
        # the start says `desk_folder: true`; `false` leaves the desk alone.
        if body.get("ws") is not None and body.get("desk_folder") is not False and getattr(state, "prefs", None):
            changed = await asyncio.to_thread(set_desk_home, request, body["ws"], str(folder),
                                              body.get("desk_folder") is not True)
            if changed:
                bells.announce(request, {"what": "desk", "id": changed["id"], "desk": changed["name"],
                                         "home": str(folder), "show": False})
        state.proposals.drop(str(folder))             # taken up: no longer a proposal waiting
        return {"team": next(t for t in state.teams.public() if t["id"] == team["id"]), "sessions": sessions,
                "worktrees": {k: v for k, v in folders.items() if v != str(folder)}}

    @app.post("/api/teams/{team_id}/{action}", tags=["Teams"], summary="Continue, pause, stop, reset or restart a team")
    async def teams_act(request: Request, team_id: str, action: str) -> dict:
        director = request.app.state.teams
        if team_id not in director.teams:
            raise ApiError(404, "no such team")
        if action == "reset":
            if not request.app.state.cfg.allow_write:
                raise ApiError(403, "a reset deletes files — start Argus with --allow-write")
            try:
                said = await asyncio.to_thread(director.reset, team_id)
            except ValueError as e:
                raise ApiError(409, str(e)) from e
            return {"team": next(t for t in director.public() if t["id"] == team_id), **said}
        if action == "restart":
            return await restart_team(request, team_id)
        act = {"go": director.go, "pause": director.pause, "stop": director.stop}.get(action)
        if act is None:
            raise ApiError(400, "action is go, pause, stop, reset or restart")
        await asyncio.to_thread(act, team_id)
        # Stop `{kill: true}`: and end every session of the team — its agents and its checks —
        # with everything running in them. What it wrote (the log, the files, any worktree) stays.
        ended = []
        if action == "stop":
            try:
                body = await request.json()
            except Exception:
                body = {}
            if isinstance(body, dict) and body.get("kill"):
                for name in director.sessions_of(team_id):
                    if await asyncio.to_thread(tmux.session_exists, request.app.state.socket, name):
                        try:
                            await asyncio.to_thread(tmux.run, tmux.kill_argv(request.app.state.socket, name))
                            ended.append(name)
                        except tmux.TmuxError:
                            pass
        return {"team": next(t for t in director.public() if t["id"] == team_id), "ended": ended}

    @app.get("/api/teams/{team_id}/chat", tags=["Teams"], summary="A team's turns as a conversation")
    async def teams_chat(request: Request, team_id: str) -> dict:
        """`{turns: [...], working: [...]}` — every turn in the team's log, oldest first: `who` (the
        step), `kind` (agent, check, argus), `role`, `judge`, `round`, `status` (a verdict, PASS/FAIL,
        START/STOP), `at`, `text`, and `changes` — what that turn changed in its folder (files with
        lines added and removed), when Argus could take a picture of it. `working`: the steps whose
        turn it is now."""
        director = request.app.state.teams
        team = director.teams.get(team_id)
        if not team:
            # 200, not 404: a window still open on a team forgotten a moment ago is no error.
            return {"turns": [], "working": [], "status": "gone", "gone": True}
        return await asyncio.to_thread(teams_chat_of, team)

    @app.get("/api/teams/{team_id}/diff", tags=["Teams"], summary="What one turn of a team changed, as a diff")
    async def teams_diff(request: Request, team_id: str, turn: int, path: str | None = None) -> dict:
        """`{patch}`: the unified diff of the turn numbered `turn` in /chat (one file's, with `path`)."""
        team = request.app.state.teams.teams.get(team_id)
        if not team:
            raise ApiError(404, "no such team")
        change = (await asyncio.to_thread(teams_chat_of, team, True)).get(turn)
        if not change:
            raise ApiError(404, "no picture of what that turn changed")
        said = await asyncio.to_thread(turndiff.patch, change["before"], change["after"], path, _team_files(team, change))
        if said is None:
            raise ApiError(404, "that change can no longer be read")
        return {"patch": said}

    @app.get("/api/teams/{team_id}/reset", tags=["Teams"], summary="What a reset of this team would do")
    async def teams_reset_plan(request: Request, team_id: str) -> dict:
        """`{folder, files, run, log, declared}` — the files a reset (or a restart) would delete,
        resolved from the team's `reset:` globs, the command it would run and what becomes of the
        log. What the person confirms, before anything is touched."""
        team = request.app.state.teams.teams.get(team_id)
        if not team:
            raise ApiError(404, "no such team")
        plan = await asyncio.to_thread(teams.reset_plan, team["folder"], team["graph"].get("reset"))
        return {**plan, "declared": bool(team["graph"].get("reset")), "file": (team.get("spec") or {}).get("file")}

    async def restart_team(request: Request, team_id: str) -> dict:
        """Stop, end the team's sessions, reset, read its team file again, start from round 1 — same
        id, same name, same launchers. The agents start with fresh conversations; the log of the
        run before is archived (unless `reset.log` says otherwise)."""
        state = request.app.state
        director = state.teams
        team = director.teams[team_id]
        spec = dict(team.get("spec") or {})
        if not spec.get("graph"):
            raise ApiError(409, "this team was started before restart existed — start it again from Team")
        if not state.cfg.allow_write:
            raise ApiError(403, "a restart deletes files and starts agents — start Argus with --allow-write")
        # What it is now: the team file read afresh, when it came from one.
        source = Path(spec["file"]) if spec.get("file") else None
        if source and source.is_file():
            try:
                fresh = await asyncio.to_thread(teams.from_yaml, source.read_text(encoding="utf-8"))
            except ValueError as e:
                raise ApiError(409, f"{source} does not read as a team any more: {e}") from e
            spec["graph"] = fresh["graph"]
            for key, to in (("gate", "gate"), ("rounds", "max_rounds")):
                if fresh.get(key):
                    spec[to] = fresh[key]
            goal = fresh.get("goal") or team["goal"]
        else:
            goal = team["goal"]
        agents = dict(spec.get("agents") or {})
        first = next(iter(agents.values()), None)
        for n in spec["graph"]["nodes"]:
            if n["kind"] == "agent" and n["id"] not in agents and first:
                agents[n["id"]] = {**first, "worktree": bool(n.get("worktree")) and bool(first.get("worktree"))}
        await asyncio.to_thread(director.stop, team_id, "restarted")
        ended = []
        for name in director.sessions_of(team_id):
            if await asyncio.to_thread(tmux.session_exists, state.socket, name):
                with contextlib.suppress(tmux.TmuxError):
                    await asyncio.to_thread(tmux.run, tmux.kill_argv(state.socket, name))
                    ended.append(name)
        reset = await asyncio.to_thread(director.reset, team_id)
        await asyncio.to_thread(director.forget, team_id)
        body = {**spec, "name": team["name"], "goal": goal, "agents": agents, "id": team_id,
                "path": spec.get("path") or team["folder"]}
        started = await teams_create(request, body)
        # A clean desk too: the windows of sessions that ended — an earlier run's, a stray shell's —
        # go; the team's own are spared (its agents start on their turn, their windows wait).
        tidied = {}
        if spec.get("ws") is not None and getattr(state, "prefs", None):
            mine = {n["session"] for n in state.teams.teams[team_id]["graph"]["nodes"] if n.get("session")}
            tidied = await tidy_desks(request, desk_id=spec.get("ws"), spare=mine)
        return {**started, "reset": reset, "ended": ended, "tidied": tidied}

    @app.delete("/api/teams/{team_id}", tags=["Teams"], summary="Forget a finished team")
    async def teams_forget(request: Request, team_id: str) -> dict:
        director = request.app.state.teams
        team = director.teams.get(team_id)
        if team and team["status"] not in ("done", "stopped"):
            raise ApiError(409, "stop the team first")
        director.forget(team_id)
        return {"teams": director.public()}

    @app.get("/api/resume", tags=["Sessions"], summary="Agents lost with the tmux server that held them")
    async def resume_list(request: Request) -> dict:
        """`{lost: [{name, agent, cwd, conversation, how, command, lost_at}]}`: sessions that held an
        agent when their tmux server went away — a reboot, or the server dying. A session that
        ended while its server stayed up is not here: that one was closed on purpose. `how` is
        `resume` (the same conversation) or `fresh` (a new one in the same folder, because which
        conversation it was is not known)."""
        return {"lost": request.app.state.resume.lost()}

    @app.post("/api/resume", tags=["Sessions"], summary="Bring lost agents back")
    async def resume_start(request: Request, body: dict) -> dict:
        """`{names: [...]}`. Each comes back under its old name, in its old folder, resuming its
        conversation where that is known — only names on the lost list, with the command this
        server recorded, never one sent in the request."""
        names = body.get("names")
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            raise ApiError(400, "names must be a list of session names")
        ledger = request.app.state.resume
        lost = ledger.data["lost"]
        started, skipped = [], []
        home = str(Path.home())
        for name in names[:resume.MAX_AT_ONCE]:
            record = lost.get(name)
            if record is None:
                skipped.append({"name": name, "why": "not on the lost list"})
                continue
            if await asyncio.to_thread(tmux.session_exists, request.app.state.socket, name):
                skipped.append({"name": name, "why": "a session of that name is already running"})
                continue
            try:
                how = await asyncio.to_thread(resume.bring_back, request.app.state.socket, record, name, home)
            except (tmux.TmuxError, ValueError) as e:
                skipped.append({"name": name, "why": str(e)})
                continue
            started.append({"name": name, "how": how})
            del lost[name]
            # On the register again straight away, so the next reading does not call it new.
            ledger.data["sessions"][name] = {**record, "seen": time.time()}
        ledger.save()
        return {"started": started, "skipped": skipped, "lost": ledger.lost()}

    @app.post("/api/resume/forget", tags=["Sessions"], summary="Stop offering lost agents back")
    async def resume_forget(request: Request, body: dict) -> dict:
        names = body.get("names")
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            raise ApiError(400, "names must be a list of session names")
        request.app.state.resume.forget(names)
        return {"lost": request.app.state.resume.lost()}

    def _backup_path(request: Request) -> Path:
        path = request.app.state.backup
        if not path:
            raise ApiError(404, "backups are not kept by this Argus")
        return path

    @app.get("/api/backup", tags=["Sessions"], summary="Where the agents are backed up, and how the last copy went")
    async def backup_get(request: Request) -> dict:
        """`{places, last, every, sessions}`: the folders copied into, the last copy's report (`at`, `sessions`,
        `conversations`, `bytes`, and per place `ok`/`written`/`error`), seconds between copies, and how many
        sessions there are to keep now."""
        said = backup.load(_backup_path(request))
        return {**said, "every": backup.EVERY, "sessions": len(backup.sessions_of(request.app.state.resume.data))}

    @app.post("/api/backup", tags=["Sessions"], summary="Choose where the agents are backed up")
    async def backup_set(request: Request, body: dict) -> dict:
        """`{places: [folder, …]}` (at most four; an empty list stops the copies). Each must be a whole path that
        exists or can be made, where Argus may write. A copy starts at once."""
        path = _backup_path(request)
        places = body.get("places")
        if not isinstance(places, list) or len(places) > 4:
            raise ApiError(400, "places must be a list of at most four folders")
        try:
            checked = list(dict.fromkeys(backup.check_place(p) for p in places))
        except ValueError as e:
            raise ApiError(400, str(e)) from None
        said = backup.load(path)
        said["places"] = checked
        backup.save(path, said)
        if checked:
            asyncio.get_running_loop().create_task(backup_now(request.app))
        return {**backup.load(path), "every": backup.EVERY}

    @app.post("/api/backup/now", tags=["Sessions"], summary="Back the agents up now")
    async def backup_run(request: Request) -> dict:
        _backup_path(request)
        report = await backup_now(request.app)
        if report is None:
            raise ApiError(409, "no folder chosen yet, or a copy is already running")
        return {"last": report}

    @app.get("/api/backup/look", tags=["Sessions"], summary="What a backup holds")
    async def backup_look(request: Request, place: str) -> dict:
        """The sessions a backup folder would bring back (name, agent, folder, conversation), when it was made
        and on which machine. 200 `{error}` when the folder holds no backup: a page asks while you type."""
        try:
            return await asyncio.to_thread(backup.look, backup.check_place(place))
        except ValueError as e:
            return {"error": str(e)}

    @app.post("/api/backup/restore", tags=["Sessions"], summary="Bring the agents back from a backup")
    async def backup_restore(request: Request, body: dict) -> dict:
        """`{place}`. Conversations are put back where missing or shorter; desks, notes and to-dos only where
        there are none; the sessions go on the lost list, which the Sessions screen offers back."""
        try:
            place = backup.check_place(body.get("place") or "")
            await asyncio.to_thread(backup.look, place)
        except ValueError as e:
            raise ApiError(400, str(e)) from None
        try:
            alive = {one["name"] for one in await asyncio.to_thread(tmux.list_sessions, request.app.state.socket)}
        except tmux.TmuxError:
            alive = set()                         # no server: nothing is running, all can come back
        done = await asyncio.to_thread(backup.restore, place, Path.home(), request.app.state.resume, alive,
                                       _backup_path(request).parent, request.app.state.notes)
        return {**done, "lost": request.app.state.resume.lost()}

    @app.post("/api/tmux/seen", tags=["Sessions"], summary="Say you have seen an agent waiting, and nothing needs doing")
    async def tmux_seen(request: Request, body: dict) -> dict:
        """`{sessions: [...]}`. Each agent that is waiting stops asking for you — no amber on its
        desk, its window or the counts — until it has worked and stopped again. Kept on the
        server, so every device agrees. A session that is not waiting is left alone."""
        names = body.get("sessions")
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            raise ApiError(400, "sessions must be a list of session names")
        seen = request.app.state.agents.dismiss(names)
        # The bell that rang for that wait is answered too, on every page.
        bells.announce(request, {"what": "seen", "sessions": seen})
        return {"seen": seen, "states": await agent_states(request)}

    async def agent_states(request: Request) -> dict[str, dict]:
        watch = request.app.state.agents
        if watch.task is None:
            # Asleep: take one reading now, so this answer is not empty while the sampler wakes.
            await asyncio.to_thread(watch.tick)
        return watch.states()

    @app.get("/api/ssh/info", tags=["Files"], summary="Where to reach this machine over SSH, for the mount wizard")
    async def ssh_info(request: Request) -> dict:
        """`{user, hosts, host, port}` — the user Argus runs as, the names and addresses this machine
        answers to (the config's `address` first), and sshd's port. What the commands are written with."""
        return await asyncio.to_thread(sshmount.info, request.app.state.addresses, request.app.state.cfg.address)

    @app.post("/api/ssh/setup", tags=["Files"], summary="One command that mounts a folder on your computer")
    async def ssh_setup(request: Request, body: dict) -> dict:
        """`{path, user, host, port, point, drive, base}` → `{sh, ps1, until}`: one-line commands
        for macOS/Linux and Windows, behind a link usable once for 15 minutes, that make a key, let
        it in here, install the tool and mount the folder. Full token only (it can let a key in)."""
        here = under_roots(request, str(body.get("path") or ""))
        info = await asyncio.to_thread(sshmount.info, request.app.state.addresses, request.app.state.cfg.address)
        name = re.sub(r"[^\w.-]+", "-", here.name or "argus")
        spec = {"path": str(here), "user": str(body.get("user") or info["user"]), "host": str(body.get("host") or info["host"]),
                "port": int(body.get("port") or info["port"]), "point": str(body.get("point") or f"~/mnt/{name}"),
                "drive": str(body.get("drive") or "Z:"), "name": name}
        for k in ("user", "host", "point", "drive"):
            if not re.fullmatch(r"[\w.@~/:+-]{1,200}", spec[k]):
                raise ApiError(400, f"{k} has characters that do not belong in it")
        base = str(body.get("base") or "").rstrip("/")
        if not re.fullmatch(r"https?://[\w.:\[\]-]+(/proxy/\d+)?", base):
            raise ApiError(400, "base is the address Argus is reached at, like http://host:8090")
        ident = request.app.state.ssh_setups.make({**spec, "base": base})
        return {"sh": f"curl -fsSLk {base}/ssh-setup/{ident}.sh | sh",
                "ps1": f"irm {base}/ssh-setup/{ident}.ps1 | iex", "minutes": sshmount.SETUP_TTL // 60}

    @app.post("/api/ssh/authorize", tags=["Files"], summary="Let a public key in, so SSH asks no password")
    async def ssh_authorize(body: dict) -> dict:
        """`{key}` — one public key line (id_ed25519.pub…), appended to ~/.ssh/authorized_keys of the
        user Argus runs as, unless it is there already. It gives that key a shell on this machine:
        the full token only (it already has a terminal here), and the journal records it."""
        try:
            return await asyncio.to_thread(sshmount.authorize, str(body.get("key") or ""))
        except sshmount.BadKey as e:
            raise ApiError(400, str(e)) from e
        except OSError as e:
            raise ApiError(500, f"could not write the key: {e.strerror}") from e

    @app.get("/api/themes", tags=["Setup"], summary="The themes: Argus's interface and terminals, as one file each")
    async def list_themes(request: Request) -> dict:
        """`{themes: [{id, name, type, colors, terminal, author, source}], broken: [{file, source,
        error}], folder}` — `source` is builtin or yours; yours are `<config>/themes/<id>.json`, and
        one with a built-in's id replaces it."""
        found, broken = themes.available(BUILTIN_THEMES, request.app.state.themes)
        return {"themes": found, "broken": broken, "folder": str(request.app.state.themes)}

    @app.post("/api/themes", tags=["Setup"], summary="Save a theme of yours")
    async def save_theme(request: Request, body: dict) -> dict:
        """A theme as `/api/themes` lists them (`id` optional: made from the name). Every colour is
        checked to be a colour — `#rgb`, `#rrggbb`, `#rrggbbaa`, `rgb()` — and nothing else is kept."""
        if request.app.state.themes == Path("/nonexistent"):
            raise ApiError(409, "this Argus has no config folder to keep themes in")
        try:
            return await asyncio.to_thread(themes.save, request.app.state.themes, body)
        except themes.BadTheme as e:
            raise ApiError(400, str(e)) from e

    @app.delete("/api/themes/{theme_id}", tags=["Setup"], summary="Delete a theme of yours")
    async def delete_theme(request: Request, theme_id: str) -> dict:
        """Only one of yours: a built-in has no file here to delete (yours replacing it goes, and
        the built-in is back)."""
        if not await asyncio.to_thread(themes.delete, request.app.state.themes, theme_id):
            raise ApiError(404, f"no theme of yours called {theme_id}")
        return {"deleted": theme_id}

    @app.post("/api/themes/import", tags=["Setup"], summary="Read a theme from iTerm2, Windows Terminal or VS Code")
    async def import_theme(body: dict) -> dict:
        """`{text, filename}` → the theme, not saved: what the editor opens to look at and save. An
        Argus theme, an `.itermcolors`, a Windows Terminal scheme (or its whole settings.json) or a
        VS Code colour theme."""
        text = str(body.get("text") or "")
        if len(text) > 2_000_000:
            raise ApiError(413, "that file is far too big to be a theme")
        try:
            return await asyncio.to_thread(themes.import_theme, text, str(body.get("filename") or ""))
        except themes.BadTheme as e:
            raise ApiError(400, str(e)) from e

    @app.get("/api/viewers", tags=["Files"], summary="The viewers and editors mounted for some files")
    async def list_viewers(request: Request) -> dict:
        """`{packs: [{name, title, description, files, entry, edits, binary, source}], broken:
        [{folder, source, error}], folder}` — `source` is builtin or yours; `folder` is where
        yours go (`<config>/viewers/<name>/viewer.json`). A pack of yours with a built-in's
        name replaces it."""
        packs, broken = viewerpacks.available(BUILTIN_VIEWERS, request.app.state.viewers)
        return {"packs": packs, "broken": broken, "folder": str(request.app.state.viewers)}

    @app.get("/api/languages", tags=["Setup"], summary="The interface languages available")
    async def list_languages(request: Request) -> list[dict]:
        return languages.available(BUILTIN_LANG, request.app.state.lang)

    @app.get("/api/language/{code}", tags=["Setup"], summary="One language catalogue")
    async def one_language(request: Request, code: str) -> dict:
        try:
            path = languages.locate(code, BUILTIN_LANG, request.app.state.lang)
        except languages.BadLanguage as e:
            raise ApiError(400, str(e)) from e
        entry = languages.read(path) if path else None
        if not entry:
            raise ApiError(404, f"no language called {code}")
        return entry

    @app.post("/api/language", tags=["Setup"], summary="Add or replace a language catalogue")
    async def import_language(request: Request, body: dict) -> dict:
        """Anyone can translate the catalogue and add it here; it is a flat JSON object
        keyed by the English strings, so it needs no tooling to produce."""
        try:
            code, name, strings = languages.parse(body)
        except languages.BadLanguage as e:
            raise ApiError(400, str(e)) from e
        try:
            languages.save(request.app.state.lang, code, name, strings)
        except OSError as e:
            raise ApiError(500, f"could not save the language: {e.strerror}") from e
        return {"code": code, "name": name, "count": len(strings)}

    @app.get("/api/prefs", tags=["Setup"], summary="Everything the browser remembers, from here")
    async def read_prefs(request: Request) -> dict:
        """The desks, the windows and where they sit, the prompt library, the placeholder sets,
        the shortcuts, the theme — the sixty keys that used to live only in one browser's
        storage.

        Two things become possible by moving them here, and they are the two people ask for: a
        desk made at the desk exists on the phone, and something that is not a browser can read
        the workspace — a script that wants the prompt library, an agent that has just started
        three jobs and could lay out a desk to watch them in.

        The version comes with the document and is what a full replacement has to present.
        """
        version, doc = prefs.load(request.app.state.prefs)
        return {"version": version, "prefs": doc}

    @app.get("/api/since", tags=["Setup"], summary="What happened while you were not looking")
    async def what_happened(request: Request, at: float, folder: list[str] = Query(default=[])) -> dict:
        """Everything that changed since a moment, in one answer.

        The question this app exists for is not "what is happening" — a screen full of
        terminals already says that, and says it whether or not any of it is new. It is "did
        anything happen while I was away, and does it need me". That question can only be
        answered by the machine: the browser was closed.

        Four sources, because four different things count as news. An agent that rang. A
        session that appeared. An orchestration that ended or is stuck on a question. And
        files that were written — which is the only evidence there is that a job produced
        something, and the one thing none of the others can tell you.

        The folders are the caller's business: the desks are the browser's idea, not this
        server's, so it says which ones it cares about rather than being second-guessed. One
        that has gone, or that points outside the roots, is skipped rather than refused —
        this is a summary, and a summary that 404s because one desk moved is no summary.
        """
        state = request.app.state
        now = time.time()
        seen = max(0.0, float(at))

        rung = [b for b in bells.store(request)["list"] if b["at"] >= seen]

        try:
            live = await asyncio.to_thread(tmux.list_sessions, state.socket)
        except tmux.TmuxError:
            live = []
        fresh = [s for s in live if s.get("created", 0) >= seen]

        # Ended while you were away, or waiting on an answer — both are reasons to look.
        told = [runs.as_told(r, now) for r in runs.store(request).values()]
        worth = [r for r in told if r["state"] != "running"
                 or any(a.get("state") == "asking" for step in r.get("steps", [])
                        for a in step.get("agents", []))]

        written: list[dict] = []
        looked: list[str] = []
        for raw in dict.fromkeys(folder):            # the same desk folder twice is one walk
            try:
                where = under_roots(request, raw)
            except ApiError:
                continue
            if not where.is_dir():
                continue
            looked.append(str(where))
            written.extend(await asyncio.to_thread(files.changed_since, where, seen))

        # Newest first across every folder, and deduplicated: two desks in the same tree
        # would otherwise report the same file twice.
        unique = {f["path"]: f for f in written}
        newest = sorted(unique.values(), key=lambda f: -f["mtime"])[:40]

        return {
            "at": seen,
            "now": now,
            "bells": rung,
            "sessions": sorted(fresh, key=lambda s: -s.get("created", 0)),
            "runs": sorted(worth, key=lambda r: -r.get("at", 0)),
            "files": newest,
            "folders": looked,
        }

    @app.post("/api/drops/keep", tags=["Writing"], summary="How long a dropped file is kept")
    async def set_drops_keep(request: Request, body: dict) -> dict:
        """Set `drop_keep_days`, write it to the config, and sweep straight away.

        A setting rather than a button, and one of the very few the browser may change: it
        decides that files get deleted, so it belongs in the file everybody reads to find out
        what this server does, next to `drop_dir` — not in the preferences, which are the
        browser's own memory and are not where anybody would look for "why did my file go".

        Only one key is written, and only this one. The config is a document people edit by
        hand and comment; re-dumping it to change a number would quietly erase what they
        wrote, so the line is replaced in place.
        """
        state = request.app.state
        if not state.cfg.allow_write:
            raise ApiError(403, "this server is read-only — start it with --allow-write to change that")
        try:
            days = int(body.get("days"))
        except (TypeError, ValueError):
            raise ApiError(400, "`days` must be a whole number of days, 0 for keeping everything") from None
        if days < 0 or days > 3650:
            raise ApiError(400, "`days` must be between 0 and 3650")
        if days and not state.cfg.drops():
            raise ApiError(400, "there is no `drop_dir` to sweep")
        if not state.config_path:
            raise ApiError(409, "this server was not started from a config file")

        state.cfg.set_in_file(Path(state.config_path), "drop_keep_days", days)
        # At once, rather than at the next daily sweep: somebody who just typed 7 wants to
        # know what that means for the folder they are looking at, not tomorrow.
        gone = await asyncio.to_thread(fsops.sweep_drops, state.cfg.drops(), days) if days else []
        for one in gone:
            print(f"drops: removed {one} (older than {days} days)", flush=True)
        return {"ok": True, "days": days, "removed": len(gone)}

    @app.patch("/api/prefs", tags=["Setup"], summary="Change some of them, leaving the rest alone")
    async def patch_prefs(request: Request, body: dict) -> dict:
        """Merge the keys you send into whatever is there now, and nothing else.

        This is how the browser saves, and the reason it is a merge rather than a replacement:
        last-write-wins on the whole document loses a desk made on the phone the moment a laptop
        saves an older copy of everything. Two devices changing different keys both keep their
        change; two devices changing the same key still resolve to the last one, and there is no
        honest way around that without asking somebody which they meant.

        A key sent as `null` is removed, which is how a browser says it has stopped keeping
        something.
        """
        changes = body.get("changes")
        if not isinstance(changes, dict):
            raise ApiError(400, "send {changes: {key: value}} — a null value removes a key")
        store = request.app.state.prefs
        version, doc = prefs.load(store)
        # Desks the page never saw (made by the server for an agent) survive its save — see
        # prefs.keep_unseen_desks. Only from a page that says what it knew; an old one saves as before.
        known = (body.get("known") or {}).get("workspaces") if isinstance(body.get("known"), dict) else None
        if isinstance(changes.get("workspaces"), list) and isinstance(known, list):
            desks, top = prefs.keep_unseen_desks(doc.get("workspaces") or [], changes["workspaces"], known)
            # A desk closed on the machine (an agent's close_desk) is not saved back by a page that
            # had not heard yet.
            gone = set(doc.get("closedDesks") or [])
            desks = [w for w in desks if not (isinstance(w, dict) and w.get("id") in gone)] or desks
            changes = {**changes, "workspaces": desks,
                       "wsSeq": max(top, int(changes.get("wsSeq") or doc.get("wsSeq") or 0))}
        try:
            prefs.save(store, version + 1, prefs.merge(doc, changes))
        except (ValueError, OSError) as e:
            raise ApiError(413 if isinstance(e, ValueError) else 500, str(e)) from e
        return {"version": version + 1, "changed": sorted(changes),
                **({"workspaces": changes["workspaces"], "wsSeq": changes["wsSeq"]}
                   if isinstance(known, list) and "workspaces" in changes else {})}

    @app.put("/api/prefs", tags=["Setup"], summary="Replace the whole document")
    async def put_prefs(request: Request, body: dict) -> dict:
        """The whole thing at once — an import, a restore, a browser adopting a machine that has
        nothing yet.

        It must present the version it believes it is replacing. A mismatch is a 409 carrying the
        current document, so the caller can look at what changed underneath rather than
        discovering later that an afternoon of window-moving went away. `version: 0` is "there
        should be nothing here", which is exactly what a first upload means.
        """
        doc = body.get("prefs")
        if not isinstance(doc, dict):
            raise ApiError(400, "send {version: n, prefs: {…}}")
        store = request.app.state.prefs
        version, current = prefs.load(store)
        if int(body.get("version", -1)) != version:
            raise ApiError(409, f"this is version {version}, not {body.get('version')} — "
                                "read it again and merge")
        try:
            prefs.save(store, version + 1, doc)
        except (ValueError, OSError) as e:
            raise ApiError(413 if isinstance(e, ValueError) else 500, str(e)) from e
        return {"version": version + 1}

    @app.get("/api/todo", tags=["Setup"], summary="The list of things to do")
    async def list_todo(request: Request) -> dict:
        """Kept on the server rather than in the browser, so the note you wrote at the desk is
        on the phone as well. That is the whole reason it is here and not in the preferences."""
        return {"items": todo.load(request.app.state.todo)}

    @app.post("/api/todo", tags=["Setup"], summary="Add something to do")
    async def add_todo(request: Request, body: dict) -> dict:
        store = request.app.state.todo
        try:
            items, made = todo.add(todo.load(store), str(body.get("note", "")),
                                   str(body.get("status", "open")), str(body.get("due") or ""), body.get("remind"))
        except ValueError as e:
            raise ApiError(400, str(e)) from e
        todo.save(store, items)
        return made

    @app.patch("/api/todo/{ident}", tags=["Setup"], summary="Change one: its words, its state, its deadline or reminder (by id or #number)")
    async def edit_todo(request: Request, ident: str, body: dict) -> dict:
        store = request.app.state.todo
        try:
            # Who moved it, when an agent did: its name in the journal, and the session it said.
            by = str(body.get("by") or "") if request.scope.get("argus_agent") else ""
            when = {k: body[k] for k in ("due", "remind") if k in body}
            items, found = todo.change(todo.load(store), ident,
                                       body.get("note"), body.get("status"), by, **when)
        except ValueError as e:
            raise ApiError(400, str(e)) from e
        if not found:
            raise ApiError(404, "there is nothing here with that id")
        todo.save(store, items)
        return found

    @app.delete("/api/todo/{ident}", tags=["Setup"], summary="Take one off the list")
    async def drop_todo(request: Request, ident: str) -> dict:
        store = request.app.state.todo
        items, gone = todo.remove(todo.load(store), ident)
        if not gone:
            raise ApiError(404, "there is nothing here with that id")
        todo.save(store, items)
        return {"removed": ident}

    @app.get("/api/bookmarks", tags=["Setup"], summary="The bookmarks: web addresses kept, each with a description")
    async def list_bookmarks(request: Request) -> dict:
        """For every desk and every device, newest first. An agent may read, add and change them."""
        return {"items": bookmarks.load(request.app.state.bookmarks)}

    @app.post("/api/bookmarks", tags=["Setup"], summary="Keep a web address, with a title and a description")
    async def add_bookmark(request: Request, body: dict) -> dict:
        """The same address twice is one bookmark: its words are brought up to date, and the
        answer says `already: true`."""
        store = request.app.state.bookmarks
        by = str(body.get("by") or "") if request.scope.get("argus_agent") else ""
        try:
            items, made, already = bookmarks.add(bookmarks.load(store), body.get("url"),
                                                 body.get("title"), body.get("note"), by)
        except ValueError as e:
            raise ApiError(400, str(e)) from e
        bookmarks.save(store, items)
        bells.announce(request, {"what": "bookmarks"})
        return {**made, "already": already}

    @app.patch("/api/bookmarks/{ident}", tags=["Setup"], summary="Change a bookmark's address, title or description (by id or number)")
    async def edit_bookmark(request: Request, ident: str, body: dict) -> dict:
        store = request.app.state.bookmarks
        by = str(body.get("by") or "") if request.scope.get("argus_agent") else ""
        try:
            items, found = bookmarks.change(bookmarks.load(store), ident, body.get("url"),
                                            body.get("title"), body.get("note"), by)
        except ValueError as e:
            raise ApiError(400, str(e)) from e
        if not found:
            raise ApiError(404, "there is no bookmark with that id or number")
        bookmarks.save(store, items)
        bells.announce(request, {"what": "bookmarks"})
        return found

    @app.delete("/api/bookmarks/{ident}", tags=["Setup"], summary="Forget a bookmark")
    async def drop_bookmark(request: Request, ident: str) -> dict:
        store = request.app.state.bookmarks
        items, gone = bookmarks.remove(bookmarks.load(store), ident)
        if not gone:
            raise ApiError(404, "there is no bookmark with that id or number")
        bookmarks.save(store, items)
        bells.announce(request, {"what": "bookmarks"})
        return {"removed": gone["id"], "n": gone["n"]}

    @app.get("/api/favourites", tags=["Files"], summary="Pinned folders, kept on the server")
    async def list_favourites(request: Request) -> dict:
        return favourites.describe_all(favourites.load(request.app.state.favourites))

    @app.post("/api/favourites", tags=["Files"], summary="Pin or unpin a folder")
    async def toggle_favourite(request: Request, body: dict) -> dict:
        """Pinning is jailed; unpinning is not, and the difference is the whole of this.

        A favourite is a folder somebody kept. Folders get renamed, moved and deleted, and the
        pin outlives them — which is fine, it goes grey and says so. What was not fine is that
        removing it went through the jail too, and the jail refuses a path that is not there.
        So the one favourite you certainly want gone was the one that could not be removed.
        Reported exactly that way.

        Taking something *off* a list needs no path on disk: the entry was jailed on the way
        in, so matching the stored string is enough and nothing can be smuggled by it. Putting
        one *on* still resolves strictly — you cannot bookmark your way out, and a typo should
        not become a favourite.
        """
        raw = str(body.get("path", ""))
        group = favourites.group_of(body.get("group"))
        store = request.app.state.favourites
        paths = favourites.load(store)

        target = raw if raw in paths.get(group, []) else str(favourites_target(request, raw))
        paths, pinned = favourites.toggle(paths, group, target)
        favourites.save(store, paths)
        return {"pinned": pinned, "group": group, "favourites": favourites.describe_all(paths)}

    @app.get("/api/stat", tags=["Files"], summary="Size and modification time, for watching a file")
    async def stat_path(request: Request, path: str, missing_ok: bool = False) -> dict:
        """Just enough to notice a file has changed: a window watching a report being
        regenerated polls this rather than re-downloading the whole thing. `missing_ok=1`:
        a file that is not there answers `{missing: true}` rather than 404 — a window watching
        a file that was deleted (a team's log after a Reset) asked every few seconds and got an
        error each time."""
        from .safepath import Denied, NotFound

        try:
            target = request.app.state.jail.resolve(path)
        except NotFound:
            if missing_ok:
                return {"missing": True}
            raise ApiError(404, "not found") from None
        except Denied:
            raise ApiError(403, "outside the configured roots") from None
        st = target.stat()
        # Whether it is a folder: "is this a place a session can start" is asked of it too.
        return {"path": str(target), "mtime": int(st.st_mtime), "size": st.st_size,
                "type": "directory" if target.is_dir() else "file"}

    @app.post("/api/tmux/source", tags=["Setup"], summary="Hand the tmux config to every session, after trying it safely")
    async def source_conf(request: Request, body: dict) -> dict:
        """Make every session pick up the configuration file.

        tmux options are per-server, so one source-file reaches every session on it —
        there is nothing to do per session. The file is tried on a throwaway server first,
        because sourcing runs it and a bad line can end the server everything is in.
        """
        state = request.app.state
        path = tmux.conf_path()
        if not os.path.isfile(path):
            raise ApiError(404, f"no configuration file at {path}")

        if not bool(body.get("force")):
            complaint = await asyncio.to_thread(tmux.check_conf, path)
            if complaint:
                raise ApiError(400, f"the file was refused on a test server: {complaint}")

        try:
            said = await asyncio.to_thread(tmux.source_conf, state.socket, path)
        except tmux.TmuxError as e:
            raise ApiError(502, str(e)) from e
        return {"path": path, "message": said}

    async def _known(request: Request, session: str) -> str:
        """Only a session tmux itself reported, the same rule attaching follows."""
        name = str(session or "")
        if not await asyncio.to_thread(tmux.session_exists, request.app.state.socket, name):
            raise ApiError(404, f"no tmux session named {name!r}")
        return name

    @app.post("/api/tmux/style", tags=["Sessions"], summary="Dress one session, without touching the config")
    async def dress(request: Request, body: dict) -> dict:
        """Put a look on one session, live.

        A look in the config file belongs to the server and dresses everything; this
        dresses the session named and leaves the rest alone. Only style options are
        accepted, from a fixed list — see tmux.STYLE_OPTIONS.
        """
        name = await _known(request, str(body.get("session", "")))
        options = body.get("options")
        if not isinstance(options, dict):
            raise ApiError(400, "options must be an object")
        try:
            await asyncio.to_thread(tmux.style, request.app.state.socket, name, options)
        except tmux.TmuxError as e:
            raise ApiError(400, str(e)) from e
        return {"session": name, "set": sorted(options)}

    @app.get("/api/tmux/whoami", tags=["Sessions"], summary="Which session a process on this machine runs in")
    async def tmux_whoami(request: Request, pid: int) -> dict:
        """`{session}` — the tmux session whose pane the process `pid` descends from, or null.
        For a program whose environment does not say (Codex's MCP servers get no TMUX_PANE): it
        sends its own pid and is told where it is. Only processes on this machine, only the
        sessions of this Argus's tmux server."""
        return {"session": await asyncio.to_thread(tmux.session_of_pid, request.app.state.socket, int(pid))}

    @app.get("/api/tmux/cwd", tags=["Sessions"], summary="The directory a session is really in")
    async def pane_directory(request: Request, session: str, missing_ok: bool = False) -> dict:
        """Where this session actually is, and how well that is known.

        Not the same thing as the folder a desk was given: that one decides where a file
        browser lands and what a hand-over sentence says, while this is the directory the
        work is really happening in. Telling the other agent to look somewhere its
        counterpart never was is a whole round wasted.

        `cwd_source` says where the answer came from, best first — `agent` (the program said
        so, in the pane option `@argus_cwd`), `process` (read from the process that holds the
        terminal), `tmux` (tmux's own observation), `start` (the directory the pane was made
        in). `cwd_live` is false only for the last, which is history rather than news.
        """
        # `missing_ok=1`: a window asking about its own session, which may have been ended from
        # elsewhere a moment ago — `{gone: true}`, not a 404 in the console of every open page.
        try:
            name = await _known(request, session)
            found = await asyncio.to_thread(paths.pane_where, request.app.state.socket, name)
        except (ApiError, tmux.TmuxError):
            # Gone between two questions to tmux: the same answer as gone before the first.
            if missing_ok:
                return {"session": session, "gone": True}
            raise
        # Where the answer came from travels with it. A directory the agent declared, one
        # read off the process holding the terminal, one tmux observed, and the one the pane
        # was made in are four different degrees of true, and a browser that is told which
        # can say the right sentence instead of a plausible one.
        return where_answer(name, found)

    @app.get("/api/tmux/cwds", tags=["Sessions"], summary="Where several sessions are, in one look")
    async def pane_directories(request: Request, sessions: str = "") -> dict:
        """`sessions`: names one per line — a desk's terminals, together, with one tmux call.
        Only what tmux lists is answered; the rest is `{gone: true}`."""
        names = [s for s in sessions.split("\n") if s][:200]
        found = await asyncio.to_thread(paths.pane_wheres, request.app.state.socket, names)
        return {"sessions": {n: (where_answer(n, f) if f else {"session": n, "gone": True}) for n, f in found.items()}}

    def where_answer(name: str, found: dict) -> dict:
        return {
            "session": name,
            "cwd": found["cwd"],
            "cwd_source": found["source"],
            "cwd_live": found["live"],
            # Where the pane was made, always, and not as a fallback: a session dragged onto
            # a desk keeps the folder it was born in, and that fact does not stop being true
            # when a better answer exists. Both are shown, so neither has to stand for the
            # other.
            "started_in": found["began"],
            "command": found["command"],
            # `command` is what tmux sees — often the wrapper, `node`. `agent` is what is
            # actually running in there, found by looking at the whole tty.
            "agent": found["agent"],
            "model": found["model"],
        }

    @app.get("/api/tmux/copymode", tags=["Sessions"], summary="Is this session showing history rather than the live end")
    async def read_copy_mode(request: Request, session: str, missing_ok: bool = False) -> dict:
        """Is this session showing history rather than the live end? `missing_ok=1`: a window's
        own poll, for a session that may have been ended elsewhere — `{gone: true}`, not a 404."""
        try:
            name = await _known(request, session)
            return await asyncio.to_thread(tmux.copy_mode, request.app.state.socket, name)
        except (ApiError, tmux.TmuxError):
            if missing_ok:
                return {"session": session, "gone": True, "in_mode": False}
            raise

    @app.get("/api/tmux/copymodes", tags=["Sessions"], summary="Copy mode of several sessions, in one look")
    async def read_copy_modes(request: Request, sessions: str = "") -> dict:
        """`sessions`: names one per line. Every terminal on a page asks together, once per
        round, with one tmux call — only what tmux lists is answered, the rest is `gone`."""
        names = [s for s in sessions.split("\n") if s][:200]
        return {"sessions": await asyncio.to_thread(tmux.copy_modes, request.app.state.socket, names)}

    @app.post("/api/tmux/copymode", tags=["Sessions"], summary="Back to the live end")
    async def exit_copy_mode(request: Request, body: dict) -> dict:
        """Leave history and return to the live end."""
        name = await _known(request, str(body.get("session", "")))
        state = await asyncio.to_thread(tmux.copy_mode, request.app.state.socket, name)
        try:
            left = await asyncio.to_thread(tmux.leave_copy_mode, request.app.state.socket, name)
        except tmux.TmuxError as e:
            raise ApiError(502, str(e)) from e
        # Saying *why* nothing happened is the difference between a button that is broken
        # and a button that had nothing to do.
        return {"left": left, "alternate": state["alternate"]}

    @app.get("/api/tmux/buffer", tags=["Sessions"], summary="The last thing copied inside tmux")
    async def tmux_buffer(request: Request) -> dict:
        """The last thing copied inside tmux, so it can reach the device's clipboard."""
        try:
            text = await asyncio.to_thread(tmux.show_buffer, request.app.state.socket)
        except tmux.TmuxError as e:
            raise ApiError(502, str(e)) from e
        return {"text": text, "chars": len(text)}

    @app.post("/api/tmux/new", tags=["Sessions"], summary="Start a session")
    async def new_session(request: Request, body: dict) -> dict:
        state = request.app.state
        try:
            name = tmux.check_name(str(body.get("name", "")))
        except tmux.BadName as e:
            raise ApiError(400, str(e)) from e
        if await asyncio.to_thread(tmux.session_exists, state.socket, name):
            raise ApiError(409, f"a session called {name} is already there")

        where = body.get("path")
        if where:
            where = str(under_roots(request, str(where)))

        try:
            await asyncio.to_thread(tmux.run, tmux.new_argv(state.socket, name, where))
        except tmux.TmuxError as e:
            raise ApiError(502, str(e)) from e
        return {"name": name, "path": where}

    @app.get("/api/who", tags=["Sessions"],
             summary="What is on this machine, in one answer, for an agent")
    async def who(request: Request) -> dict:
        """The one call an agent makes first.

        The same facts the browser assembles from four requests, put together on this side: the
        sessions, who is in each one and in which folder, which of them are asking for a person,
        and where the machine is. An agent that has to make four calls to find out who else is
        working will make none.
        """
        state = request.app.state
        try:
            sessions = await asyncio.to_thread(tmux.list_sessions, state.socket)
        except Exception:
            sessions = []
        try:
            said = await asyncio.to_thread(tmux.declared, state.socket)
        except Exception:
            said = {}
        # Who has rung and not been answered, as far as this server knows: the last bell each
        # session rang, kept if it was a question rather than a finish. `asking` is the whole
        # point of the call — an agent deciding whether to bother somebody wants to know if
        # somebody is already being bothered.
        rung = getattr(state, "bells", None) or {}
        waiting = set()
        for bell in list(rung.get("list", [])):
            if not bell.get("session"):
                continue
            if bell.get("why") == "asking":
                waiting.add(bell["session"])
            else:
                waiting.discard(bell["session"])
        try:
            seen = await agent_states(request)
        except Exception:
            seen = {}
        out = []
        for one in sessions:
            name = one["name"]
            told = said.get(name) or {}
            looked = seen.get(name) or {}
            out.append({
                "name": name,
                "windows": one.get("windows"),
                "attached": bool(one.get("attached")),
                # What a hook declared wins; otherwise what is visibly running there.
                "agent": told.get("agent") or looked.get("agent"),
                "model": told.get("model"),
                "folder": told.get("cwd"),
                "wants_you": name in waiting,
                # working | waiting | None (no agent seen), and since when — worked out from the
                # pane, so it needs no hook: see app/agentstate.py.
                "state": looked.get("state"),
                "state_since": looked.get("since"),
            })
        return {
            "machine": os.uname().nodename,
            "sessions": out,
            "asking": [x["name"] for x in out if x["wants_you"]],
            "launchers": [one.name for one in launch.configured(state.cfg)],
        }

    # How many sentences may be pushed into other sessions in a minute, and how many things may
    # be started in one. Not a security boundary — the launcher list is that — but a brake on the
    # failure this arrangement invites: A pokes B, B pokes A, and by morning there are nine
    # hundred lines of two robots talking.
    #
    # The launch number was six and that was wrong: a runaway loop does hundreds, while a
    # deliberate fan-out — four referees and an editor, three roles on one repository — is five
    # or eight in a few seconds, and hitting a wall halfway through leaves half an orchestra
    # running. Measured against the examples in `scripts/`: two of the three tripped it.
    # Twelve, and both are config keys, because whoever runs a fan-out of twenty knows they are.
    RELAY_A_MINUTE = int(getattr(cfg, "relay_a_minute", 0) or 30)
    STARTS_A_MINUTE = int(getattr(cfg, "launches_a_minute", 0) or 12)
    lately: dict[str, list[float]] = {}

    def too_fast(kind: str, cap: int) -> bool:
        now = time.time()
        seen = [t for t in lately.get(kind, []) if now - t < 60]
        seen.append(now)
        lately[kind] = seen
        return len(seen) > cap

    @app.post("/api/relay", tags=["Sessions"],
              summary="Hand a sentence to another session, the way a person would")
    async def relay(request: Request, body: dict) -> dict:
        """Type text into another session, and press return if asked.

        This is what the browser does when you drop a prompt onto a terminal, offered to the
        thing already sitting in a session: *I have finished, go and look*. It carries text and
        not a prompt from the library: an agent that wants one reads it (GET /api/prefs, the
        `prompts` tool) and fills it in, or simply writes the sentence, which is what it is good at.

        The same care as everywhere else: bracketed paste, and the return as a separate write a
        moment later, or an input box that reads writes rather than lines swallows it.
        """
        state = request.app.state
        to = str(body.get("to", "")).strip()
        text = str(body.get("text", ""))
        if not to or not text:
            raise ApiError(400, "relay wants `to` (a session) and `text`")
        if not await asyncio.to_thread(tmux.session_exists, state.socket, to):
            raise ApiError(404, f"there is no session called {to}")
        if too_fast("relay", RELAY_A_MINUTE):
            raise ApiError(429, f"more than {RELAY_A_MINUTE} relays in a minute — something is "
                                "talking to itself; nothing was sent. Raise `relay_a_minute` in "
                                "the config if you meant it.")
        try:
            await asyncio.to_thread(launch.seed, state.socket, to, text, bool(body.get("run")))
        except tmux.TmuxError as e:
            raise ApiError(502, str(e)) from e
        return {"to": to, "characters": len(text), "sent": bool(body.get("run"))}

    @app.get("/api/launchers", tags=["Sessions"], summary="What this machine can start")
    async def launchers(request: Request, versions: bool = False) -> dict:
        """The list a browser is allowed to pick from, and whether each one is really here.

        `available` is `null` when the answer is not knowable: a command with a pipe or a
        `&&` in it is a shell line rather than a program, and checking the PATH for it would
        be a guess dressed as a fact.

        `?versions=1` also runs each of them with `--version`, which is a second question and
        deliberately a second request: finding out a word is on the PATH is free, and starting
        three node programs to ask their version costs about two seconds. The box appears with
        its choices; the versions arrive after and fill themselves in.
        """
        # One shell for the lot, and remembered: asked one at a time this took 2.9 seconds,
        # which is a button that looks broken and then works.
        return {"launchers": await asyncio.to_thread(launch.describe, request.app.state.cfg, versions)}

    @app.get("/api/agents/updates", tags=["Sessions"], summary="Whether Claude Code, Codex and Gemini are out of date")
    async def agent_updates() -> dict:
        """`{agents: [{agent, name, installed, latest, outdated, how, command}]}` — the newest from the npm
        registry (remembered an hour), the installed one from its own `--version`; `how` is npm, brew or claude
        (`claude update`), "" when it cannot be told."""
        return {"agents": await asyncio.to_thread(agentupdate.state)}

    @app.post("/api/agents/update", tags=["Sessions"], summary="Update Claude Code, Codex or Gemini")
    async def agent_update(request: Request, body: dict) -> dict:
        """`{agent}` → `{ok, installed, command, code, output}`: the update that matches how it was installed,
        run in a login shell. Sessions already open keep the version they started with until restarted."""
        from . import journal
        agent = str(body.get("agent") or "")
        try:
            said = await asyncio.to_thread(agentupdate.update, agent)
        except ValueError as e:
            raise ApiError(400, str(e)) from None
        journal.note(request.scope, f"updated {agent} with “{said['command']}”: " + (f"now {said['installed']}" if said["ok"] else "failed"))
        request.app.state.__dict__["stale_agents"] = [0.0, {}]     # asked again at the next reading
        return said

    @app.post("/api/tmux/launch", tags=["Sessions"], summary="Start an agent, with its first instruction")
    async def launch_agent(request: Request, body: dict) -> dict:
        """Create a session, start a launcher in it, wait for it to settle, type the prompt.

        Only a launcher **named in the config** can be started, which is what keeps this from
        being "run anything" — the terminal next to it always was, but an endpoint that takes
        a command line is a different thing to leave on a network.

        The return says what actually happened rather than only that it worked: whether the
        thing settled before the wait ran out, and whether the return was pressed. A prompt
        typed into an agent that was still drawing its banner is the failure this is designed
        around, so when `ready` is false the text is left sitting there unsent, for you.
        """
        state = request.app.state
        chosen = launch.named(state.cfg, str(body.get("launcher", "")))
        if not chosen:
            raise ApiError(400, "no launcher of that name — see /api/launchers")

        try:
            name = tmux.check_name(str(body.get("name", "")))
        except tmux.BadName as e:
            raise ApiError(400, str(e)) from e
        if await asyncio.to_thread(tmux.session_exists, state.socket, name):
            raise ApiError(409, f"a session called {name} is already there")

        where = body.get("path")
        if where:
            where = str(under_roots(request, str(where)))

        if too_fast("start", STARTS_A_MINUTE):
            raise ApiError(429, f"more than {STARTS_A_MINUTE} launches in a minute — nothing was "
                                "started. A machine fills up quietly; raise `launches_a_minute` "
                                "in the config if this is a fan-out you meant.")
        # Options chosen in the box, by name: the flags are made here, from agentflags' table,
        # and only from what this agent's own --help says it takes.
        command = chosen.command
        options = body.get("options") or {}
        if options:
            program = agentflags.program_of(chosen.command) or ""
            version = (await asyncio.to_thread(launch.versions, [program])).get(program, "") if program else ""
            text = await asyncio.to_thread(agentflags.help_of, program, version) if program else ""
            try:
                flags = agentflags.flags_for(chosen.command, text, options)
            except ValueError as e:
                raise ApiError(400, str(e)) from e
            # An agent may start another one, not one that asks nobody anything: the choices
            # marked dangerous (--dangerously-skip-permissions and its kind) are the person's.
            if request.scope.get("argus_agent") and agentflags.dangerous(chosen.command, text, options):
                raise ApiError(403, "an agent's key cannot start an agent that asks nobody before acting — "
                                    "that choice is the person's, from the New session box")
            if flags:
                command = " ".join([chosen.command.rstrip(), *(launch.shell_quote(f) for f in flags)])
        try:
            await asyncio.to_thread(launch.start, state.socket, name, where, command)
        except tmux.TmuxError as e:
            raise ApiError(502, str(e)) from e

        prompt = str(body.get("prompt") or "")
        wants_return = bool(body.get("run"))
        settled = None
        if prompt:
            if body.get("wait", True) and chosen.command.strip():
                # The request is held while this waits, which is why the cap here is twelve
                # seconds rather than the module's own twenty-five: a browser on a train should
                # not be holding a POST open while an agent thinks. Ask for longer with
                # `wait_seconds` when you are driving this from a script and do not care.
                patience = float(body.get("wait_seconds") or 12)
                settled = await asyncio.to_thread(launch.wait_until_settled, state.socket, name,
                                                  min(max(patience, 1.0), 60.0))
            else:
                settled = True
            # Never the return into something still drawing: the text goes in either way, and
            # an unsettled launcher keeps the Enter for the person watching.
            await asyncio.to_thread(launch.seed, state.socket, name, prompt,
                                    wants_return and bool(settled))
        # And, if asked, tell whoever has the app open that it is there.
        #
        # Not by writing into their desks from here: the arrangement of a desk belongs to the
        # browser, and a server appending a window to a document the browser is also editing is
        # a merge conflict waiting for the one moment you are dragging something. It says a
        # session started; each open page decides, and the page that started it from its own
        # New-session sheet never asks for this because it has already put the window where it
        # wanted it.
        if body.get("desk"):
            said = {"what": "started", "name": name, "launcher": chosen.name}
            # A desk by name: that one, made if it is not there yet, rather than whichever desk
            # each open page happens to be showing.
            if isinstance(body["desk"], str) and body["desk"].strip():
                desk, _ = await asyncio.to_thread(ensure_desk, request, " ".join(body["desk"].split())[:40])
                said["desk"] = desk["name"]
                said["desk_id"] = desk["id"]
            bells.announce(request, said)
        return {
            "name": name,
            "path": where,
            "launcher": chosen.name,
            "command": command,
            "seeded": bool(prompt),
            "ready": settled,
            "sent": bool(prompt) and wants_return and bool(settled),
        }

    @app.post("/api/desks/close", tags=["Sessions"], summary="Close a desk: its windows go, its sessions stay")
    async def close_desk(request: Request, body: dict) -> dict:
        """`{desk}` (its name) or `{id}`: the desk taken out of the preferences and every open page
        told (`desk-closed`) — sessions are not touched. Its id is remembered as closed, so a page
        that has not heard yet cannot save it back. Not the last desk (409). Agents reach it as a
        request (`close_desk`), asked of the person unless let through."""
        store = request.app.state.prefs
        version, doc = prefs.load(store)
        desks = [w for w in doc.get("workspaces") or [] if isinstance(w, dict)]
        name = " ".join(str(body.get("desk") or "").split()).lower()
        desk = next((w for w in desks if (body.get("id") is not None and w.get("id") == body.get("id"))
                     or (name and str(w.get("name", "")).lower() == name)), None)
        if desk is None:
            raise ApiError(404, "no such desk")
        if len(desks) < 2:
            raise ApiError(409, f"{desk.get('name')} is the only desk — there has to be one")
        left = [w for w in desks if w is not desk]
        closed = ([*(doc.get("closedDesks") or []), desk.get("id")])[-50:]
        changes = {"workspaces": left, "closedDesks": closed}
        if doc.get("ws") == desk.get("id"):
            changes["ws"] = left[0].get("id")
        await asyncio.to_thread(prefs.save, store, version + 1, prefs.merge(doc, changes))
        bells.announce(request, {"what": "desk-closed", "id": desk.get("id"), "desk": desk.get("name")})
        return {"closed": desk.get("name"), "id": desk.get("id"), "windows": len(desk.get("desktop") or [])}

    @app.post("/api/desks", tags=["Sessions"], summary="Make a desk, or find one by name, and show it")
    async def make_desk(request: Request, body: dict) -> dict:
        """`{name, folder?, show?}` — what "open a desk called pippo" means to an agent;
        `{rename: "Desk 11", name: "Pippo"}` renames one.

        Found by name (any case) if it exists, made empty if not. `folder` is the place its
        browsers and new sessions start — set on a new desk, and changed on one that exists.
        `show` (default true) asks the open pages to switch to it; a page that is not open sees
        it the next time it is. Nothing here removes or rearranges a desk you have.
        """
        name = " ".join(str(body.get("name") or "").split())[:40]
        if not name:
            raise ApiError(400, "a desk needs a name")
        # `rename`: the desk called that is called `name` from now on. Done here, on the machine,
        # and told to the pages: a page keeps its desks in memory and saves them whole, so a name
        # changed only in the stored preferences came back the next time any page saved.
        # "Rename the desk" from an agent means *its* desk: no `rename`, but the session asking —
        # the desk holding that session, when there is exactly one.
        if not body.get("rename") and body.get("rename_mine") and body.get("asker"):
            body["rename"] = desk_of_session(request, str(body["asker"]))
        if body.get("rename"):
            try:
                desk = await asyncio.to_thread(rename_desk, request, " ".join(str(body["rename"]).split()), name)
            except KeyError:
                raise ApiError(404, no_such_desk(request, str(body["rename"]), str(body.get("asker") or ""))) from None
            except ValueError as e:
                raise ApiError(409, str(e)) from e
            bells.announce(request, {"what": "desk", "id": desk["id"], "desk": desk["name"], "renamed": True,
                                     "show": bool(body.get("show", False))})
            return {"id": desk["id"], "name": desk["name"], "made": False, "folder": desk.get("home")}
        folder = str(under_roots(request, body["folder"])) if body.get("folder") else None
        # `session`: put a window on that session in the desk — an existing one, nothing started.
        # Only a window: what is in the session is not touched, so it needs nobody's OK. Checked
        # before the desk is made, so a wrong name leaves nothing behind.
        shown = None
        if body.get("session"):
            try:
                shown = tmux.check_name(str(body["session"]))
            except ValueError as e:
                raise ApiError(400, str(e)) from e
            names = [s["name"] for s in await asyncio.to_thread(tmux.list_sessions, request.app.state.socket)]
            if shown not in names:
                raise ApiError(404, f"no session called {shown}")
        try:
            desk, made = await asyncio.to_thread(ensure_desk, request, name, folder)
        except (ValueError, OSError) as e:
            raise ApiError(500, str(e)) from e
        # A desk that was already there takes the folder too: "make the folder of the desk X be Y"
        # is the same call as making X with it. Told to the pages, which keep their desks in memory.
        if folder and not made:
            changed = await asyncio.to_thread(set_desk_home, request, desk["id"], folder)
            if changed:
                desk = changed
                bells.announce(request, {"what": "desk", "id": desk["id"], "desk": desk["name"], "home": folder,
                                         "show": False})
        if body.get("show", True):
            bells.announce(request, {"what": "desk", "id": desk["id"], "desk": desk["name"], "show": True})
        if shown:
            bells.announce(request, {"what": "started", "name": shown, "desk_id": desk["id"], "desk": desk["name"]})
        return {"id": desk["id"], "name": desk["name"], "made": made, "folder": desk.get("home"),
                **({"session": shown} if shown else {})}

    @app.post("/api/desks/gone", tags=["Sessions"], summary="Close the windows whose session has ended")
    async def close_gone(request: Request, body: dict | None = None) -> dict:
        """`{desk?}` — every desk, or the one named: its windows on tmux sessions that no longer
        exist are taken off, on the machine and on every open page. Only windows: no session is
        touched (they have already ended), so an agent's key may do it. → `{closed: {desk: [names]}}`."""
        return {"closed": await tidy_desks(request, desk=str((body or {}).get("desk") or ""))}

    async def tidy_desks(request: Request, desk: str = "", desk_id=None, spare: set | None = None) -> dict:
        """Take the windows of ended sessions off the desks (one by name or id, or all), sparing
        `spare` — a team's own sessions about to start again."""
        names = {s["name"] for s in await asyncio.to_thread(tmux.list_sessions, request.app.state.socket)} | (spare or set())
        only = " ".join(desk.split()).lower()
        store = request.app.state.prefs
        version, doc = prefs.load(store)
        closed: dict[str, list[str]] = {}
        spaces = []
        for w in doc.get("workspaces") or []:
            if isinstance(w, dict) and (not only or str(w.get("name", "")).lower() == only) and (desk_id is None or w.get("id") == desk_id):
                gone = [x.get("name") for x in w.get("desktop") or [] if x.get("kind") == "term" and x.get("name") not in names]
                if gone:
                    closed[w.get("name", "")] = gone
                    w = {**w, "desktop": [x for x in w["desktop"] if not (x.get("kind") == "term" and x.get("name") in gone)]}
            spaces.append(w)
        if closed:
            await asyncio.to_thread(prefs.save, store, version + 1, prefs.merge(doc, {"workspaces": spaces}))
            bells.announce(request, {"what": "gone-closed", "closed": closed})
        return closed

    @app.get("/api/git/worktrees", tags=["Sessions"], summary="The working directories of a repository")
    async def list_worktrees(request: Request, path: str) -> dict:
        state = request.app.state
        try:
            here = under_roots(request, path)
        except ApiError as e:
            # A folder not there yet — typed into New session, to be made on Start — is no
            # repository, which is the answer; not a 404 (the page asks while you type).
            if e.status == 404:
                return {"repo": None, "worktrees": [], "missing": True}
            raise
        top = await asyncio.to_thread(gitwork.top_of, here)
        if not top:
            return {"repo": None, "worktrees": []}
        try:
            found = await asyncio.to_thread(gitwork.worktrees, top)
        except gitwork.GitError as e:
            raise ApiError(502, str(e)) from e
        return {"repo": str(top), "worktrees": found}

    @app.get("/api/git/status", tags=["Files"], summary="What differs from the last commit, under a folder")
    async def git_status(request: Request, path: str, quick: bool = False) -> dict:
        """`{repo, folder, under, branch, detached, head: {short, subject, author, when}, files:
        [{path, state, code, staged, was, add, del}], branches}` — `repo: null` outside a
        repository. Paths are relative to the folder asked about, and only what is under it is
        listed. `quick=1` answers `{repo}` alone — and `{repo: null}`, not a 403 or 404, for a
        folder Argus does not serve: a terminal asks it about wherever its shell happens to be.
        Read only."""
        try:
            here = under_roots(request, path)
        except ApiError as e:
            if quick and e.status in (403, 404):
                return {"repo": None}
            raise
        try:
            return await asyncio.to_thread(gitview.status, here, quick)
        except gitview.GitError as e:
            raise ApiError(502, str(e)) from e

    @app.get("/api/git/diff", tags=["Files"], summary="The patch: uncommitted work, the last commit, or against a branch")
    async def git_diff(request: Request, path: str, what: str = "work", ref: str = "", file: str = "") -> Response:
        """Plain text, as `git diff` writes it. `what`: work (not committed, new files included) |
        last (the last commit) | ref (the work tree against `ref`, a branch or commit). `file`
        narrows it to one file, relative to `path`. Past 4 MB it is cut and says so in
        `x-truncated`. Read only."""
        here = under_roots(request, path)
        try:
            text, cut = await asyncio.to_thread(gitview.diff, here, what, ref, file)
        except gitview.GitError as e:
            raise ApiError(400, str(e)) from e
        return Response(text, media_type="text/plain; charset=utf-8",
                        headers={"cache-control": "no-store", **({"x-truncated": "1"} if cut else {})})

    @app.post("/api/git/worktree", tags=["Sessions"], summary="Add a working directory on its own branch")
    async def add_worktree(request: Request, body: dict) -> dict:
        """A second checkout of the same repository, on its own branch.

        Writing, so it needs `--allow-write`: it makes a directory, and one that git will go
        on believing in until somebody removes it properly.
        """
        state = request.app.state
        if not state.cfg.allow_write:
            raise ApiError(403, "this server is read-only — start it with --allow-write to change that")
        here = under_roots(request, str(body.get("path", "")))
        top = await asyncio.to_thread(gitwork.top_of, here)
        if not top:
            raise ApiError(400, f"{here} is not inside a git repository")
        if too_fast("worktree", STARTS_A_MINUTE):
            raise ApiError(429, f"more than {STARTS_A_MINUTE} worktrees in a minute — nothing was "
                                "made. A disk fills up quietly; `launches_a_minute` raises this "
                                "too.")
        try:
            branch = launch.check_branch(str(body.get("branch", "")))
        except ValueError as e:
            raise ApiError(400, str(e)) from e

        wanted = body.get("to")
        target = Path(str(wanted)) if wanted else gitwork.suggested_path(top, branch)
        # Where a worktree may go is where anything else may go: inside the roots. Otherwise
        # Argus would make a checkout it cannot then browse, edit or open a session in.
        try:
            state.jail.resolve(str(target.parent))
        except PathError:
            raise ApiError(403, f"{target} would be outside the configured roots") from None

        try:
            made = await asyncio.to_thread(gitwork.add, top, target, branch)
        except gitwork.GitError as e:
            raise ApiError(409, str(e)) from e
        return made

    @app.delete("/api/git/worktree", tags=["Sessions"], summary="Remove a working directory")
    async def drop_worktree(request: Request, path: str, force: bool = False) -> dict:
        state = request.app.state
        if not state.cfg.allow_write:
            raise ApiError(403, "this server is read-only — start it with --allow-write to change that")
        here = under_roots(request, path)
        top = await asyncio.to_thread(gitwork.top_of, here)
        if not top:
            raise ApiError(400, f"{here} is not inside a git repository")
        if Path(str(top)) == Path(str(here)):
            raise ApiError(400, "that is the repository itself, not one of its worktrees")
        try:
            await asyncio.to_thread(gitwork.remove, top, here, force)
        except gitwork.GitError as e:
            raise ApiError(409, str(e)) from e
        return {"removed": str(here)}

    @app.post("/api/tmux/note", tags=["Sessions"], summary="Write what a session is for")
    async def session_note(request: Request, body: dict) -> dict:
        """`{session, note}` — a line of your own about what the session is for, shown under its
        name. Kept in tmux as the session option `@argus_note`: it goes when the session goes, follows
        a rename, and a new session with the same name starts without it. Empty removes it."""
        name = await _known(request, str(body.get("session", "")))
        try:
            note = await asyncio.to_thread(tmux.set_note, request.app.state.socket, name, str(body.get("note") or ""))
        except tmux.TmuxError as e:
            raise ApiError(400, str(e)) from e
        return {"session": name, "note": note}

    @app.post("/api/tmux/rename", tags=["Sessions"], summary="Rename a session")
    async def rename_session(request: Request, body: dict) -> dict:
        state = request.app.state
        try:
            name = tmux.check_name(str(body.get("name", "")))
            to = tmux.check_name(str(body.get("to", "")))
        except tmux.BadName as e:
            raise ApiError(400, str(e)) from e
        try:
            await asyncio.to_thread(tmux.run, tmux.rename_argv(state.socket, name, to))
        except tmux.TmuxError as e:
            raise ApiError(502, str(e)) from e
        return {"name": to}

    @app.post("/api/tmux/restart-agent", tags=["Sessions"], summary="Restart a session's agent on the same conversation")
    async def restart_agent(request: Request, body: dict) -> dict:
        """The agent in `session` ended and started again in the same session, folder and
        conversation (`claude --resume <id>`, `codex resume <id>`) — on the version installed now,
        and with the plugin as it is now. What it said before stays: it is the same conversation.

        Asks rather than acts in two cases, answered 200 `{ask, how, command}`: `ask: "working"` —
        the agent is busy and a restart stops what it is doing (`force: true` goes ahead); `ask:
        "fresh"` — which conversation it is is not known, so it would start a new one in the same
        folder (`fresh: true` goes ahead). Otherwise `{restarted, how, command}`."""
        state = request.app.state
        try:
            name = tmux.check_name(str(body.get("session", "")))
        except tmux.BadName as e:
            raise ApiError(400, str(e)) from e
        if not await asyncio.to_thread(tmux.session_exists, state.socket, name):
            raise ApiError(404, f"no session called {name}")
        told = dict(bells.store(request)["conversations"])
        now = await asyncio.to_thread(resume.snapshot, state.socket, state.agents.names, told)
        record = (now or {}).get(name)
        if not record:
            raise ApiError(400, f"no agent is running in {name}")
        try:
            line, how = resume.command_for(record)
        except ValueError as e:
            raise ApiError(400, str(e)) from e
        working = (state.agents.states().get(name) or {}).get("state") == "working"
        if working and not body.get("force"):
            return {"ask": "working", "how": how, "command": line}
        if how == "fresh" and not body.get("fresh"):
            return {"ask": "fresh", "how": how, "command": line}
        try:
            how, line = await asyncio.to_thread(resume.restart, state.socket, name, record)
        except tmux.TmuxError as e:
            raise ApiError(502, str(e)) from e
        # Now on the version installed: off the list of old ones at once. The list is read every 30 s, and until its
        # next reading the badge came back on the session just restarted ("I press restart and the badge returns").
        cache = state.__dict__.get("stale_agents")
        if cache:
            cache[1] = {k: v for k, v in cache[1].items() if k != name}
        return {"restarted": name, "how": how, "command": line, "agent": record["agent"]}

    @app.post("/api/tmux/kill", tags=["Sessions"], summary="End a session")
    async def kill_session(request: Request, body: dict) -> dict:
        """Killing a session ends everything running in it. The UI asks first."""
        state = request.app.state
        try:
            name = tmux.check_name(str(body.get("name", "")))
        except tmux.BadName as e:
            raise ApiError(400, str(e)) from e
        try:
            await asyncio.to_thread(tmux.run, tmux.kill_argv(state.socket, name))
        except tmux.TmuxError as e:
            raise ApiError(502, str(e)) from e
        return {"killed": name}

    @app.get("/api/ports", tags=["Ports"], summary="What is listening, and what is holding it")
    async def list_ports(request: Request) -> dict:
        state = request.app.state
        found = await asyncio.to_thread(ports.listening, state.port)
        named = labels.by_pid(await asyncio.to_thread(labels.current, state.labels))
        return {
            "allow_proxy": state.cfg.allow_proxy,
            "open": sorted(state.proxied),
            "ports": labels.attach(found, named),
        }

    @app.post("/api/ports", tags=["Ports"], summary="Open or close a port for proxying")
    async def open_port(request: Request, body: dict) -> Response:
        """Opening a port also hands back the cookie the proxied page needs: its own
        stylesheets and scripts cannot carry an Authorization header."""
        state = request.app.state
        if not state.cfg.allow_proxy:
            raise ApiError(403, "proxying is off — start the server with --allow-proxy")
        port = int(body.get("port", 0))
        if not 1 <= port <= 65535:
            raise ApiError(400, "that is not a port")
        if port == state.port:
            raise ApiError(400, "that is Argus itself")

        if body.get("open"):
            state.proxied.add(port)
        else:
            state.proxied.discard(port)
        # So the next restart opens the same ports rather than none of them.
        await asyncio.to_thread(proxy.save, state.proxied_store, state.proxied)

        answer = JSONResponse({"open": sorted(state.proxied), "port": port})
        if body.get("open"):
            answer.set_cookie(
                PROXY_COOKIE, state.cfg.token,
                path="/proxy", httponly=True, samesite="lax",
            )
        return answer

    @app.post("/api/signin/finish", tags=["Ports"], summary="Hand a sign-in's answer to the program waiting for it here")
    async def finish_signin(request: Request, body: dict) -> dict:
        """`{url}` → `{status, text}`. A CLI signing in from this machine (`codex login`, `gh auth`, `gcloud`…)
        waits on its own localhost for the browser to come back; a browser elsewhere lands on *its* localhost
        and shows nothing. The address it ended on, pasted here, is requested from this machine instead —
        loopback only, the path and query as they were."""
        try:
            parts = urlsplit(str(body.get("url") or "").strip())
            port = parts.port
        except ValueError:
            port = None
            parts = None
        if not parts or parts.scheme not in ("http", "https") or parts.hostname not in ("localhost", "127.0.0.1", "::1") or not port:
            raise ApiError(400, "paste the whole address the browser ended on — it starts http://localhost:<port>/")
        if port == request.app.state.port:
            raise ApiError(400, "that is Argus itself")
        target = f"{parts.scheme}://127.0.0.1:{port}{parts.path or '/'}" + (f"?{parts.query}" if parts.query else "")
        try:
            async with httpx.AsyncClient(verify=False, timeout=20, follow_redirects=False) as client:
                got = await client.get(target)
        except httpx.HTTPError:
            raise ApiError(409, f"nothing is waiting on port {port} here — is the sign-in still running in its terminal?") from None
        return {"status": got.status_code, "port": port, "text": got.text[:2000]}

    @app.get("/api/system", tags=["The machine"], summary="CPU, memory, swap, GPUs, disks, uptime")
    async def vitals(request: Request, brief: bool = False) -> dict:
        # Sampling /proc/stat needs a real pause, so it goes to a thread.
        snap = await asyncio.to_thread(system.snapshot, request.app.state.jail.roots, brief)
        if isinstance(snap.get("processes"), list):
            named = labels.by_pid(await asyncio.to_thread(labels.current, request.app.state.labels))
            labels.attach(snap["processes"], named)
        return snap

    @app.get("/api/labels", tags=["The machine"], summary="Your notes on running processes")
    async def list_labels(request: Request) -> dict:
        """Every label whose process is still running, by pid.

        A label belongs to one process — its pid *and* the moment it started — so a pid the
        kernel has handed to something new does not inherit the note, and a label for a
        process that has ended is gone (and written out of the file) the next time this is
        read."""
        alive = await asyncio.to_thread(labels.current, request.app.state.labels)
        return {"labels": [{"pid": pid, "label": text} for pid, text in sorted(labels.by_pid(alive).items())]}

    @app.post("/api/labels", tags=["The machine"], summary="Label a process, or clear its label")
    async def set_label(request: Request, body: dict) -> dict:
        """`{"pid": 4242, "label": "cgDist rerun, Listeria batch"}` — an empty label clears it.
        At most 80 characters, one line."""
        store = request.app.state.labels
        if store is None:
            raise ApiError(503, "labels are not kept by this server (no config directory)")
        try:
            pid = int(body.get("pid"))
        except (TypeError, ValueError):
            raise ApiError(400, "send {pid: number, label: text}") from None
        if pid <= 0:
            raise ApiError(400, "send {pid: number, label: text}")
        command = await asyncio.to_thread(system.command_of, pid)
        done = await asyncio.to_thread(labels.put, store, pid, body.get("label", ""), command)
        if done is None:
            raise ApiError(404, f"no process {pid} is running")
        return done

    @app.exception_handler(ApiError)
    async def api_error(_request: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse({"error": exc.message}, status_code=exc.status)

    @app.exception_handler(RequestValidationError)
    async def bad_request(_request: Request, exc: RequestValidationError) -> JSONResponse:
        missing = ", ".join(str(e["loc"][-1]) for e in exc.errors())
        return JSONResponse({"error": f"bad or missing query parameter: {missing}"}, status_code=400)

    @app.get("/api/version", tags=["Setup"], summary="What is running here, and whether anything newer exists")
    async def version(request: Request) -> dict:
        """Answers immediately from a day-old cache; the question is only asked of GitHub
        when that cache is stale. Switched off, it answers about this machine and stops
        there, which is also what it does when there is no way out to the network."""
        cfg = request.app.state.cfg
        if not cfg.check_releases:
            said = {"running": VERSION, "latest": None, "url": None, "newer": False, "checked": 0}
        else:
            said = dict(await release.look(request.app.state, VERSION))
        # The commit, which is what tells two pulls apart; and the one on disk, when a pull has
        # happened since this server started and a restart is what is missing.
        running = getattr(request.app.state, "build", None)
        said["build"] = running
        disk = await asyncio.to_thread(build.on_disk) if running else ""
        # Only when what changed is the server's own code: the page's files arrive with a reload.
        said["pulled"] = bool(running and disk) and await asyncio.to_thread(build.needs_restart, running["commit"], disk)
        # Copies of argus-say & co. made by hand, which a pull does not update (toolcopies.py).
        said["old_tools"] = await asyncio.to_thread(toolcopies.stale_copies)
        return said

    @app.post("/api/tools/link", tags=["Setup"], summary="Replace old copies of Argus's commands with links")
    async def link_tools(request: Request) -> dict:
        """The copies `/api/version` calls old (`old_tools`), each replaced by a link into this
        checkout — so the next pull updates them too. The old file is kept beside it
        (`<name>.argus-old-<time>`). Only those exact paths; `--allow-write`."""
        if not request.app.state.cfg.allow_write:
            raise ApiError(403, "this Argus is read-only (--allow-write): it does not write outside its folders either")
        found = await asyncio.to_thread(toolcopies.stale_copies)
        try:
            done = await asyncio.to_thread(toolcopies.link, found)
        except OSError as e:
            raise ApiError(500, f"could not link them: {e}") from e
        return {"linked": done}

    @app.get("/api/overview", tags=["The machine"],
             summary="What is happening on this machine, in one cheap call")
    async def overview(request: Request) -> dict:
        """Everything a board watching several machines needs, and nothing it does not.

        This is the one door a watcher token opens, and the same answer a machine
        announces to a board that cannot reach it.
        """
        return await overview_of(request.app, request.scope.get("argus_watcher"))

    @app.get("/api/network", tags=["The machine"],
             summary="Where this machine is, where you are, and the ssh line between them")
    async def where_we_are(request: Request) -> dict:
        """Read entirely from this machine and this request — no network call, ever.

        The machine's own address comes from asking the kernel which source it would use for
        the default route, which sends nothing. Yours comes from the socket the request arrived
        on, which the server was holding anyway. The public address is deliberately *not* here:
        it needs a stranger, so it needs a press — see `/api/network/outside`.
        """
        peer, claimed = journal.where_from(request.scope)
        said = network.summary(int(getattr(request.app.state, "port", 0) or 0), peer, claimed)
        said["may_ask_outside"] = bool(request.app.state.cfg.ask_outside)
        said["would_ask"] = network.OUTSIDE[0]
        # The invented machine of the pictures (ARGUS_PRETEND): its name, its user and an address
        # from the documentation range — this card printed the real hostname, user and LAN address
        # into a published screenshot (caught by scripts/showcase.py's check, 2026-10-15).
        fake = system.pretending()
        if fake is not None:
            text = json.dumps(said)
            swaps = [(said.get("hostname") or "", fake.get("hostname", "worklab-01")),
                     (said.get("user") or "", fake.get("user", "lab"))]
            swaps += [(a.get("address", ""), fake.get("address", "192.0.2.24")) for a in said.get("addresses") or []]
            for real, made_up in sorted(swaps, key=lambda s: -len(s[0])):
                if real:
                    text = text.replace(real, made_up)
            said = json.loads(text)
        return said

    @app.post("/api/network/outside", tags=["The machine"],
              summary="Ask a stranger what this machine's public address is")
    async def from_outside(request: Request) -> dict:
        """The only thing in Argus that tells somebody else anything, and it is a POST for that
        reason: it is an action with a consequence, not a reading.

        Asking a service "what is my address" *is* telling that service your address, which is
        why nothing here does it on a timer, on load, or on anybody's behalf. The answer is
        returned and not written down: no cache, no config, no journal entry beyond the fact
        that the route was called, which the journal records for every route anyway.
        """
        cfg = request.app.state.cfg
        if not cfg.ask_outside:
            raise ApiError(403, "this machine is set not to ask anybody — `ask_outside: false`")
        for who in network.OUTSIDE:
            try:
                async with httpx.AsyncClient(timeout=6) as client:
                    got = await client.get(who, headers={"user-agent": f"argus/{VERSION}"})
                said = got.text.strip()
                if got.status_code == 200 and 6 < len(said) < 46:
                    return {"address": said, "asked": who}
            except (httpx.HTTPError, OSError):
                continue
        raise ApiError(502, "nobody answered — no way out, or both services are down")

    @app.get("/api/devices", tags=["Setup"], summary="The devices that may get in")
    async def list_devices(request: Request) -> list[dict]:
        """Names, when each was added and when each was last used. Never the tokens: only a
        hash of those is kept, and the plain form existed once, when it was created."""
        return devices.public(devices.load(request.app.state.devices))

    @app.post("/api/devices", tags=["Setup"], summary="Give a device its own token")
    async def add_device(request: Request, body: dict) -> dict:
        """Mints one and returns it **once**. There is no way to see it again — the file holds
        only a hash — which is the same bargain GitHub makes for a personal access token, and
        for the same reason.

        Only the token in the config may do this. A device cannot mint another, so a phone
        that is lost cannot be used to grow its own foothold.
        """
        try:
            entry, plain = devices.add(request.app.state.devices, str(body.get("name") or ""))
        except devices.DeviceError as e:
            raise ApiError(400, str(e)) from e
        return {
            "device": devices.public([entry])[0],
            "token": plain,
            "link": url_for(app.state.host or "127.0.0.1", app.state.port or 0, cfg).replace(
                cfg.token, plain),
        }

    @app.post("/api/devices/{device_id}", tags=["Setup"], summary="Rename a device")
    async def rename_device(request: Request, device_id: str, body: dict) -> dict:
        """The token is untouched: this is the label, not the key. Renaming does not sign
        anything out, which is the whole reason it is a separate action from revoking."""
        try:
            now = devices.rename(request.app.state.devices, device_id, str(body.get("name") or ""))
        except devices.DeviceError as e:
            raise ApiError(400 if "already" in str(e) or "needs a name" in str(e) else 404,
                           str(e)) from e
        return {"device": devices.public([now])[0]}

    @app.delete("/api/devices/{device_id}", tags=["Setup"], summary="Take a device's token back")
    async def drop_device(request: Request, device_id: str) -> dict:
        """Takes effect on the next request that device makes: the file is re-read every time
        a token is presented, precisely so that revoking is not something you have to restart
        for."""
        try:
            gone = devices.revoke(request.app.state.devices, device_id)
        except devices.DeviceError as e:
            raise ApiError(404, str(e)) from e
        syncapi.revoke_made_by(request.app.state.sync_store, "device", device_id)   # the folders it opened, shut
        return {"revoked": gone["name"]}

    @app.delete("/api/journal", tags=["Setup"], summary="Empty the journal, or the old part of it")
    async def clear_journal(request: Request, older_than: int | None = None) -> dict:
        """Everything, or everything before a cutoff given in seconds.

        The deletion is recorded like any other change — the middleware sees this request and
        writes it down — so the journal always says that it was emptied, when, and from where.
        """
        gone = journal.clear(request.app.state.journal, older_than if older_than else None)
        journal.note(request.scope, f"{gone} entries" + (f" older than {older_than}s" if older_than else ""))
        return {"ok": True, "removed": gone}

    @app.get("/api/journal", tags=["Setup"], summary="What has been done here, and what was refused")
    async def read_journal(request: Request, limit: int = 200) -> dict:
        """Most recent first. Only the token from the config may read it: a record that a
        possibly-stolen device can read is a record that tells whoever took it what you can see.
        """
        kept = journal.read(request.app.state.journal, max(1, min(int(limit), 500)))
        return {
            "entries": kept,
            # Attempts, not lines: a collapsed burst is one line and many knocks, and the
            # number a person reads at the top has to be the number of knocks.
            "refused": sum(e.get("times", 1) for e in kept if e.get("refused")),
            "since": kept[-1]["at"] if kept else None,
        }

    @app.get("/api/runnable", tags=["The machine"],
             summary="What this machine offers to start and stop")
    async def runnable(request: Request) -> list[dict]:
        """The names, and whether each is up right now. Not the commands.

        A board needs to know what it may ask for and what is already happening; it has no
        use for the shell line, and every extra thing on the wire is one more thing a leaked
        board leaks.
        """
        return runner.offered(cfg.runnable, request.app.state.socket)

    @app.post("/api/runnable/{name}/{action}", tags=["The machine"],
              summary="Start or stop one of them")
    async def run_one(request: Request, name: str, action: str) -> dict:
        """`action` is start or stop, and `name` must be something this machine published.

        No command arrives in this request and none ever will. That is what keeps a watcher
        token nearly worthless: the worst anything holding it can do is start or stop what is
        written in this machine's own config.
        """
        try:
            return await asyncio.to_thread(
                runner.act, cfg.runnable, request.app.state.socket, name, action)
        except runner.NotAllowed as e:
            raise ApiError(404, str(e)) from e
        except tmux.TmuxError as e:
            raise ApiError(502, str(e)) from e

    @app.post("/api/shutdown", tags=["The machine"], summary="Stop this Argus")
    async def shutdown(request: Request) -> dict:
        """Stops the server. Nothing here can start it again.

        That asymmetry is the whole character of this endpoint: every tmux session carries on
        untouched — Argus is a client, not their parent — but the only way back to this page
        is a shell on this machine, or a supervisor that restarts it. Which is why it takes
        `may_stop_argus` on top of `may_run`, and why the answer says so.
        """
        # Answered first, then stopped: a caller that gets a dropped connection cannot tell
        # "it worked" from "it was never reachable", and this is not a thing to be unsure of.
        async def bye() -> None:
            await asyncio.sleep(0.35)
            # SIGTERM rather than os._exit: uvicorn runs its shutdown, the lifespan closes
            # the http client and stops announcing, and open websockets are closed properly.
            os.kill(os.getpid(), signal.SIGTERM)

        asyncio.create_task(bye())
        return {
            "stopping": True,
            "sessions_keep_running": True,
            "how_to_start_it_again": "a shell on this machine, or the service that supervises it",
        }

    @app.get("/api/docs", include_in_schema=False)
    async def api_docs() -> Response:
        """Swagger UI, vendored, behind the token.

        FastAPI serves this in one line and that line fetches its JavaScript from a CDN, which
        is the one thing this project does not do — Argus runs on machines with no way out, and
        a documentation page that needs the internet is a documentation page that is not there
        when you need it. So the bundle sits in `static/vendor/` like xterm and pdf.js, and this
        route hands over the page that loads it.

        Under `/api/`, deliberately: the route list of a server that holds a shell is not a
        thing to publish, and everything under that prefix wants the token.
        """
        return serve_static("apidocs.html")

    @app.get("/manifest.webmanifest", include_in_schema=False)
    async def manifest(request: Request) -> Response:
        return app_manifest(request.headers.get("host", ""))

    # Registered last so it never shadows the API: unknown paths are the frontend's.
    @app.get("/ssh-setup/{ident}.{kind}", include_in_schema=False)
    async def ssh_setup_script(request: Request, ident: str, kind: str) -> Response:
        """The script a setup link stands for. No token: the link is the secret, short-lived."""
        one = request.app.state.ssh_setups.get(ident)
        if not one or kind not in ("sh", "ps1"):
            return Response("this link has expired — make a new one in Argus\n", status_code=404, media_type="text/plain")
        text = (sshmount.script_sh if kind == "sh" else sshmount.script_ps1)(one, one["base"], ident)
        return Response(text, media_type="text/plain; charset=utf-8", headers={"cache-control": "no-store"})

    @app.post("/ssh-setup/{ident}/key", include_in_schema=False)
    async def ssh_setup_key(request: Request, ident: str) -> Response:
        """The public key a setup script sends back: let in once, then the link takes no other. The
        same key again is fine — a script that stopped half-way (no Homebrew, no sudo) is run again."""
        one = request.app.state.ssh_setups.get(ident)
        raw = (await request.body())[:16384].decode("utf-8", "replace")
        body = sshmount.key_body(raw)
        if not one or (one["keyed"] and one["keyed"] != body):
            return Response("this link has expired or let in another key — make a new one in Argus\n",
                            status_code=410, media_type="text/plain")
        try:
            said = await asyncio.to_thread(sshmount.authorize, raw)
        except sshmount.BadKey as e:
            return Response(f"{e}\n", status_code=400, media_type="text/plain")
        one["keyed"] = body
        return Response(f"key let in: {said['key']}\n", media_type="text/plain")

    @app.get("/viewers/{name}/{rel:path}", include_in_schema=False)
    async def viewer_file(request: Request, name: str, rel: str) -> Response:
        """A file of a viewer pack, in its box: the CSP sandbox travels with every answer, so a
        pack is boxed even when its address is opened on its own. Not behind the token — the
        frame has none to send, on purpose — and there is nothing here but the packs' own files."""
        target = viewerpacks.locate(BUILTIN_VIEWERS, request.app.state.viewers, name, rel)
        if target is None:
            return Response("no such file in that viewer", status_code=404, media_type="text/plain")
        media = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        return Response(target.read_bytes(), media_type=media, headers={
            "cache-control": "no-cache", "content-security-policy": viewerpacks.CSP,
            "x-content-type-options": "nosniff", "referrer-policy": "no-referrer"})

    @app.get("/{requested:path}", include_in_schema=False)
    async def static_handler(request: Request, requested: str) -> Response:
        return serve_static(requested, request)

    @app.middleware("http")
    async def say_nothing_outward(request: Request, call_next):
        """Follow a link out of here and the other end learns nothing about this machine.

        The token is already stripped from the address bar on load, so it was never in a
        Referer; what remains is the address itself, and a private one is still worth not
        handing to github.com because somebody clicked the link in the header.
        """
        answer = await call_next(request)
        # `same-origin` and not `no-referrer`: the promise here is that the *other end* learns
        # nothing, and this keeps it — nothing is sent to another site at all. What it stops
        # throwing away is this server hearing which of its own pages a request came from,
        # which is the only way an absolute path from a proxied service can be sent home.
        answer.headers.setdefault("referrer-policy", "same-origin")
        return answer

    app.add_middleware(TokenAuthMiddleware, token=cfg.token, watchers=cfg.watchers,
                       devices_store=cfg.devices_store, agents=cfg.agents)

    @app.middleware("http")
    async def home_again(request: Request, call_next):
        """Something a proxied page asked for, with an absolute path, sent where it meant to go.

        A page served through `/proxy/8000/` gets a `<base>` tag, which corrects every
        *relative* reference in it and cannot touch an absolute one: `/static/app.js` and
        `/api/dashboard` are requests for the root of *this* server. What came back was
        Argus's own `index.html` with a 200, or — for anything under `/api/` — a flat 401,
        because the page holds a cookie scoped to `/proxy` and nothing else. Either way the
        dashboard rendered as bare markup with no script, no style and no data.

        The `Referer` says which proxied page asked. This is added *after* the auth middleware
        so that it wraps *outside* it — Starlette wraps in reverse — because `/api/dashboard`
        is refused before any handler sees it, and being refused is exactly the case that needs
        redirecting. Nothing is loosened: the address it redirects *to* is authenticated the
        same as ever, so this only sends a request somewhere it can be judged properly.

        It works at all because the referrer policy is `same-origin` rather than `no-referrer`.
        The promise that policy keeps is that *another site* learns nothing about this machine,
        and `same-origin` keeps it exactly while letting this server hear from its own pages.
        """
        came_from = re.match(r"^/proxy/(\d+)/", urlsplit(request.headers.get("referer", "")).path)
        # Whatever a proxied page asks for belongs to that page — *even when this server has a
        # file by the same name*. That was the first attempt's mistake and it was invisible in
        # testing: `/static/app.js` was corrected while `/app.js` was not, because Argus has an
        # `app.js` of its own, so a dashboard asking for the commonest filename there is got
        # Argus's own application. Argus's own assets are only ever asked for by Argus's own
        # pages, and their referer is not a proxy path.
        if came_from and not request.url.path.startswith(f"/proxy/{came_from.group(1)}/"):
            return RedirectResponse(f"/proxy/{came_from.group(1)}{request.url.path}"
                                    + (f"?{request.url.query}" if request.url.query else ""),
                                    status_code=307)
        return await call_next(request)
    # Added *after* the auth middleware, so it runs *outside* it — Starlette wraps in reverse
    # order — and therefore sees the `argus_master` / `argus_device` / `argus_watcher` that auth
    # put on the scope. Written here rather than in twenty handlers so a route added next month
    # is recorded without anybody remembering to.
    app.add_middleware(JournalMiddleware, store_of=lambda: app.state.journal)
    # Outermost: JSON answers leave compressed (app/jsongzip.py), files and streams as they are.
    app.add_middleware(JsonGzip)
    return app


async def loaded_plugins(request: Request) -> dict[str, str]:
    """The plugin each session runs now, from its processes (pluginstate.loaded_versions): one list-panes
    and the shared /proc table, kept 3 s — the states are asked every 3 s by every page open."""
    state = request.app.state
    at, said = getattr(state, "plugins_loaded", (0.0, {}))
    if time.monotonic() - at < 3:
        return said
    said = await asyncio.to_thread(lambda: pluginstate.loaded_versions(tmux.pane_pids(state.socket), procs.tree()))
    state.plugins_loaded = (time.monotonic(), said)
    return said


def at_prompt(request: Request, agent: str) -> list[str]:
    """Sessions of this agent waiting at their prompt: the sampler says waiting, and the last thing
    their hook rang was 'done' — not 'asking', which may be a permission question on screen."""
    states = request.app.state.agents.states()
    # The last word of each hook, kept across restarts (bells.last_said). 'asking' is safe too when it
    # is Claude's "waiting for your input" after a minute idle — not a permission question, where an
    # Enter would answer it.
    last = bells.last_said(request)

    def ready(s: str) -> bool:
        said = last.get(s) or {}
        if said.get("why") == "done":
            return True
        text = said.get("text") or ""
        return said.get("why") == "asking" and bool(bells.IDLE.search(text)) and not bells.PERMISSION.search(text)
    return sorted(s for s, st in states.items()
                  if st.get("agent") == agent and st.get("state") == "waiting" and ready(s))


def ensure_desk(request: Request, name: str, folder: str | None = None) -> tuple[dict, bool]:
    """The desk called `name`, made if there is none. Returns (desk, made).

    Made here rather than by the pages because there may be three of them open, and each making
    "pippo" would give you three. The desks live in the preferences, which this server keeps, so
    one append here is one desk everywhere. Only the empty desk: what goes in it is still placed
    by the page (see the `started` announcement), since a window is where a person drags things.
    """
    store = request.app.state.prefs
    version, doc = prefs.load(store)
    spaces = [dict(w) for w in (doc.get("workspaces") or []) if isinstance(w, dict)]
    found = next((w for w in spaces if str(w.get("name", "")).strip().lower() == name.lower()), None)
    if found:
        return found, False
    if not spaces:
        # A browser that has never saved a desk makes "Desk 1" (id 1) the first time it looks;
        # give it that one now, so the new desk does not take its number.
        spaces.append({"id": 1, "name": "Desk 1", "desktop": doc.get("desktop") or []})
    seq = max([int(doc.get("wsSeq") or 0)] + [int(w.get("id") or 0) for w in spaces]) + 1
    found = {"id": seq, "name": name, "desktop": []}
    if folder:
        found["home"] = folder
    spaces.append(found)
    prefs.save(store, version + 1, prefs.merge(doc, {"workspaces": spaces, "wsSeq": seq}))
    return found, True


def set_desk_home(request: Request, desk_id, folder: str, only_if_none: bool = False) -> dict | None:
    """The desk `desk_id` starts its browsers and new sessions in `folder` from now on. Returns the
    desk when it changed, None when it did not (no such desk, the same folder already, or one set
    and `only_if_none`)."""
    store = request.app.state.prefs
    version, doc = prefs.load(store)
    spaces = [dict(w) for w in (doc.get("workspaces") or []) if isinstance(w, dict)]
    found = next((w for w in spaces if w.get("id") == desk_id), None)
    if found is None or found.get("home") == folder or (only_if_none and found.get("home")):
        return None
    found["home"] = folder
    prefs.save(store, version + 1, prefs.merge(doc, {"workspaces": spaces}))
    return found


def desk_of_session(request: Request, session: str) -> str:
    """The name of the one desk with a window on `session`; ApiError when there is none or several
    (then which ones, so the agent can say)."""
    _, doc = prefs.load(request.app.state.prefs)
    mine = [str(w.get("name", "")) for w in (doc.get("workspaces") or []) if isinstance(w, dict)
            and any(isinstance(x, dict) and x.get("kind") == "term" and x.get("name") == session for x in (w.get("desktop") or []))]
    if not mine:
        raise ApiError(404, f"your session {session} is in no desk — name the desk to rename")
    if len(mine) > 1:
        raise ApiError(409, f"your session {session} is in several desks: " + ", ".join(repr(n) for n in mine) + " — name the one to rename")
    return mine[0]


def no_such_desk(request: Request, asked: str, asker: str = "") -> str:
    """The refusal that lets an agent get it right the next time: the desks there are, and — when
    it said which session it is — the desk(s) its own session is in. An agent asked to "rename my
    desk" guessed a name from its session's ("a-deruvo su codex") and got only "no desk called"."""
    _, doc = prefs.load(request.app.state.prefs)
    spaces = [w for w in (doc.get("workspaces") or []) if isinstance(w, dict)]
    said = f"no desk called {asked!r} — the desks are: " + ", ".join(repr(str(w.get("name", ""))) for w in spaces)
    if asker:
        mine = [str(w.get("name", "")) for w in spaces
                if any(x.get("kind") == "term" and x.get("name") == asker for x in (w.get("desktop") or []) if isinstance(x, dict))]
        if mine:
            said += f"; your session {asker} is in " + " and ".join(repr(n) for n in mine)
        else:
            said += f"; your session {asker} is in no desk"
    return said


def rename_desk(request: Request, was: str, name: str) -> dict:
    """The desk called `was` (any case), called `name` from now on. KeyError if there is no such
    desk, ValueError if another one already has the new name — two desks of one name would make
    every "the desk called …" after this a guess."""
    store = request.app.state.prefs
    version, doc = prefs.load(store)
    spaces = [dict(w) for w in (doc.get("workspaces") or []) if isinstance(w, dict)]
    same = lambda w, n: str(w.get("name", "")).strip().lower() == n.lower()       # noqa: E731
    found = next((w for w in spaces if same(w, was)), None)
    if found is None:
        raise KeyError(was)
    if any(same(w, name) and w is not found for w in spaces):
        raise ValueError(f"there is already a desk called {name}")
    found["name"] = name
    prefs.save(store, version + 1, prefs.merge(doc, {"workspaces": spaces}))
    return found


def under_roots(request: Request, raw: str) -> Path:
    """A path from a client, resolved — with the two ways it can fail kept apart.

    The jail is careful about this: a path that does not exist *inside* the roots is a 404 and
    one that points outside them is a 403, so an answer never confirms the existence of
    anything Argus does not serve. Seven routes then caught the common parent and said
    "outside the configured roots" for both, which is how somebody spends an afternoon
    checking a `roots:` line that was right all along because the folder they typed is simply
    not there. Reported from a worktree that would not start: `~/thing` had been moved.
    """
    from .safepath import Denied, NotFound

    try:
        return request.app.state.jail.resolve(raw)
    except NotFound:
        raise ApiError(404, f"there is nothing at {raw}") from None
    except Denied:
        raise ApiError(403, "outside the configured roots") from None


def favourites_target(request: Request, raw: str) -> Path:
    return under_roots(request, raw)


def app_manifest(host: str) -> Response:
    """The manifest, wearing the address it was asked for.

    Two Argus instances installed on one phone are two icons called Argus, drawn with the
    same picture, and nothing anywhere says which machine either of them is — which is not a
    corner case for an app whose companion exists because people run it on several machines.

    So the name carries the host as the browser asked for it. Nothing is stored and nothing
    is guessed: it is the Host header, which is what the person typed.
    """
    doc = json.loads((STATIC_DIR / "manifest.webmanifest").read_text(encoding="utf-8"))
    where = host.strip()
    if where and not where.startswith(("localhost", "127.0.0.1", "[")):
        doc["name"] = f"Argus · {where}"
        # The label under the icon is `short_name`, so that is the one that has to differ.
        # `www` is nobody's machine name, and the port belongs in the long name only.
        labels = [bit for bit in where.split(":")[0].split(".") if bit and bit != "www"]
        if labels:
            doc["short_name"] = labels[0]
    return Response(
        json.dumps(doc, ensure_ascii=False),
        media_type="application/manifest+json",
        headers={"cache-control": "no-cache"},
    )


# The app's own files, compressed once per version of each and kept: 1.9 MB of JavaScript and CSS
# went out uncompressed on every load — and, `no-cache` with nothing to revalidate against, in
# full on every reload. On an old PC over a VPN that was the slowness (measured 2026-10-14).
COMPRESSIBLE = ("text/", "application/javascript", "application/json", "image/svg+xml", "application/manifest+json")
_gzipped: dict[tuple[str, int, int], bytes] = {}


# Versioned addresses for the app's own modules and stylesheet.
#
# The page is 51 ES modules and no bundler. Over plain http (no service worker) a reload asked the
# server about every one of them ("still the same?" → 304), and the browser found them one level
# of imports at a time: on a 100 ms link the page took 1.9 s to open and 1.8 s to reload
# (measured 2026-10-14). index.html is now served with an import map that gives every module an
# address carrying its content's hash (`/js/wall.js?v=3f9c…`), which the browser may keep for
# ever — a changed file has a new address — and a `modulepreload` for each, so they are asked for
# all at once instead of in waves. Only index.html is asked again on a reload.
_versions: dict[tuple[str, int, int], str] = {}


def version_of(path: Path) -> str:
    st = path.stat()
    key = (str(path), st.st_mtime_ns, st.st_size)
    found = _versions.get(key)
    if found is None:
        import hashlib
        found = hashlib.sha1(path.read_bytes()).hexdigest()[:12]
        if len(_versions) > 2000:
            _versions.clear()
        _versions[key] = found
    return found


def versioned_modules() -> dict[str, str]:
    """'/js/wall.js' → '/js/wall.js?v=<hash>', for app.js and every module under js/."""
    out = {}
    for path in [STATIC_DIR / "app.js", *sorted((STATIC_DIR / "js").glob("*.js"))]:
        if path.is_file():
            rel = "/" + path.relative_to(STATIC_DIR).as_posix()
            out[rel] = f"{rel}?v={version_of(path)}"
    return out


def booted_modules() -> list[str]:
    """The modules app.js loads at start: its static imports, followed."""
    seen: list[str] = []
    todo = ["/app.js"]
    while todo:
        rel = todo.pop()
        if rel in seen:
            continue
        path = STATIC_DIR / rel.lstrip("/")
        if not path.is_file():
            continue
        seen.append(rel)
        text = path.read_text(encoding="utf-8")
        todo += re.findall(r"""^\s*import\s+(?:[^'";]*?\s+from\s+)?['"](/js/[\w.-]+\.js)['"]""", text, re.M)
    return seen


def render_index(html: str) -> str:
    import json as _json
    mods = versioned_modules()
    style = STATIC_DIR / "style.css"
    if style.is_file():
        html = html.replace('href="/style.css"', f'href="/style.css?v={version_of(style)}"', 1)
    html = html.replace('src="/app.js"', f'src="{mods.get("/app.js", "/app.js")}"', 1)
    m = re.search(r'(<script type="importmap">\s*)(\{.*?\})(\s*</script>)', html, re.S)
    imports = {}
    if m:
        try:
            imports = _json.loads(m.group(2)).get("imports", {})
        except ValueError:
            imports = {}
    merged = _json.dumps({"imports": {**imports, **mods}}, separators=(",", ":"))
    if m:
        html = html[:m.start(2)] + merged + html[m.end(2):]
    else:
        html = html.replace("</head>", f'<script type="importmap">{merged}</script>\n</head>', 1)
    # Preloaded: what app.js imports, directly or not — a module loaded only on demand
    # (`import('/js/…')`, the mount wizard) keeps its versioned address but is not fetched at start.
    preload = "".join(f'<link rel="modulepreload" href="{mods[m]}">' for m in booted_modules() if m in mods)
    return html.replace("</head>", preload + "\n</head>", 1)


def serve_static(requested: str, request: Request | None = None) -> Response:
    import gzip
    minify_on = request is not None and getattr(request.app.state.cfg, "minify", False)
    # The source map of a module served minified (app/minify.py): what developer tools ask for.
    if requested.endswith(".js.map") and minify_on:
        source = (STATIC_DIR / requested[:-4]).resolve()
        if source.is_relative_to(STATIC_DIR) and source.is_file():
            made = minify.minified(source, "/" + source.relative_to(STATIC_DIR).as_posix())
            if made:
                return Response(made[1], media_type="application/json", headers={"cache-control": "no-cache"})
    target = (STATIC_DIR / (requested or "index.html")).resolve()
    # Never serve outside the static directory, whatever the URL says.
    if not (target == STATIC_DIR or target.is_relative_to(STATIC_DIR)) or not target.is_file():
        index = STATIC_DIR / "index.html"
        if not index.is_file():
            return Response(PLACEHOLDER, media_type="text/html", status_code=503)
        target = index

    # Vendored libraries carry their version in the path, so they are safe to pin; so does a
    # module asked for under the address index.html gave it (`?v=` its hash, render_index). The
    # app's own files otherwise must not be, or an update never reaches an installed PWA — but
    # they say which version they are (ETag), so a reload asks "still this one?" and gets 304.
    asked_v = request.query_params.get("v") if request is not None else None
    pinned = requested.startswith("vendor/") or (asked_v is not None and asked_v == version_of(target))
    cache = "public, max-age=31536000, immutable" if pinned else "no-cache"
    media = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
    st = target.stat()
    etag = f'"{st.st_mtime_ns:x}-{st.st_size:x}{"m" if minify_on and minify.esbuild() else ""}"'
    if target.name == "index.html":
        body = render_index(target.read_text(encoding="utf-8")).encode()
        import hashlib
        etag = f'"i{hashlib.sha1(body).hexdigest()[:16]}"'
        headers = {"cache-control": "no-cache", "etag": etag, "vary": "accept-encoding"}
        if request is not None and etag in (request.headers.get("if-none-match") or ""):
            return Response(status_code=304, headers=headers)
        if request is not None and "gzip" in (request.headers.get("accept-encoding") or ""):
            headers["content-encoding"] = "gzip"
            body = gzip.compress(body, compresslevel=6, mtime=0)
        return Response(body, media_type="text/html", headers=headers)
    headers = {"cache-control": cache, "etag": etag, "vary": "accept-encoding"}
    # A viewer pack runs at an opaque origin, and a module it imports is fetched with CORS:
    # the vendored libraries are public files anyway, so they say anyone may load them.
    if requested.startswith("vendor/"):
        headers["access-control-allow-origin"] = "*"
    if request is not None and etag in (request.headers.get("if-none-match") or ""):
        return Response(status_code=304, headers=headers)
    body = None
    module = target.suffix == ".js" and (target == STATIC_DIR / "app.js" or target.parent == STATIC_DIR / "js")
    if module and minify_on:
        made = minify.minified(target, "/" + target.relative_to(STATIC_DIR).as_posix())
        if made:
            body = made[0]
    small = body is not None
    if body is None:
        body = target.read_bytes()
    wants_gzip = request is not None and "gzip" in (request.headers.get("accept-encoding") or "")
    if wants_gzip and len(body) > 1024 and media.startswith(COMPRESSIBLE):
        key = (str(target) + ("#min" if small else ""), st.st_mtime_ns, st.st_size)
        packed = _gzipped.get(key)
        if packed is None:
            packed = gzip.compress(body, compresslevel=6, mtime=0)
            if len(_gzipped) > 400:
                _gzipped.clear()
            _gzipped[key] = packed
        headers["content-encoding"] = "gzip"
        return Response(packed, media_type=media, headers=headers)
    return Response(body, media_type=media, headers=headers)


def reachable_addresses() -> list[str]:
    """Addresses another device on the network could use.

    The browser cannot work these out: served through an editor's port forward it only
    knows `localhost`, which is useless in a QR code aimed at a phone.
    """
    import socket
    import subprocess

    out = []
    try:
        raw = subprocess.run(["hostname", "-I"], capture_output=True, text=True, timeout=3).stdout
    except (OSError, subprocess.SubprocessError):
        raw = ""
    for addr in raw.split():
        # Docker bridges and loopback are not addresses a phone can reach.
        if addr.startswith(("127.", "172.17.", "172.18.", "172.19.", "172.20.", "172.21.")):
            continue
        if ":" in addr:          # keep it to IPv4: a QR is typed by nobody but scanned by phones
            continue
        out.append(addr)
    # Both spellings: on a VPN the short name is often what resolves, and it is what a
    # person types. The fully qualified one is what a browser outside the search domain
    # will need.
    names = []
    for name in (socket.gethostname(), socket.getfqdn()):
        names.append(name)
        # gethostname() often already returns the qualified form, so the short spelling
        # has to be derived rather than looked up — and the short one is what a person
        # on the VPN actually types.
        if "." in name:
            names.append(name.split(".")[0])
    for name in names:
        if name and name not in out and not name.startswith("localhost"):
            out.append(name)
    return out


def preferred_first(addresses: list[str], chosen: str = "") -> list[str]:
    """The addresses with the one to use first: the config's `address`, else the machine's full
    name (it resolves across the network), else its short name, else the first IP.

    One address matters because a browser keeps the token per address: offered three QR codes,
    a phone ends up remembered three times over, and asks again whichever one it opens next."""
    out = [a for a in addresses if a]
    if chosen:
        return [chosen] + [a for a in out if a != chosen]
    names = [a for a in out if not a.replace(".", "").isdigit()]
    full = [a for a in names if "." in a]
    first = (full or names or out or [""])[0]
    return ([first] + [a for a in out if a != first]) if first else out


def parse_listen(listen: str) -> tuple[str, int]:
    host, _, port = listen.rpartition(":")
    if not port.isdigit():
        raise ConfigError(f"`listen` is not a host:port address: {listen}")
    return (host or "0.0.0.0"), int(port)


def url_for(host: str, port: int, cfg: Config) -> str:
    """The link to open, with the token in the fragment rather than the query.

    `#token=` is never sent to the server. Not in the request line, so not in an access log,
    not in the log of any proxy on the way, and not in a `Referer` — where `?token=` is in all
    three. The page reads it from `location.hash` and scrubs it out of the bar.

    The query form is still accepted, because links and QR codes already saved on people's
    phones have to keep working; it is simply no longer the one printed.
    """
    scheme = "https" if cfg.tls() else "http"
    # 0.0.0.0 is not a usable destination — show a loopback URL and let the banner
    # mention that it is reachable from the network too.
    shown = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    return f"{scheme}://{shown}:{port}/#token={cfg.token}"


def print_qr(url: str) -> bool:
    """A code you can photograph, in the terminal.

    The one in Settings needs you to be logged in already, which is no use when getting
    logged in is the problem. `segno` is pure Python and prints with half-block
    characters; without it there is still the URL.
    """
    try:
        import segno
    except ImportError:
        print("  (pip install segno for a scannable code)")
        return False
    segno.make(url, error="m").terminal(compact=True)
    return True


def tmux_version() -> str | None:
    """What `tmux -V` says, or None if there is no tmux here.

    Worth asking once, at startup, rather than finding out one failed request at a time. The
    banner used to print happily on a machine with no tmux at all, and then every session
    screen was empty with an error nobody reads — the same shape of bug as a missing
    `python-multipart`, which also only showed up on a clean machine.
    """
    where = shutil.which("tmux")
    if not where:
        return None
    try:
        done = subprocess.run([where, "-V"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    said = (done.stdout or done.stderr or "").strip()
    return said or "tmux"


def banner(config_path: Path, created: bool, host: str, port: int, cfg: Config, sock: tmux.Socket) -> None:
    made = build.read()
    print(f"argus {VERSION}" + (f"  ({made['describe'] or made['short']}, {made['date'][:16].replace('T', ' ')})" if made else ""))
    print(f"  created {config_path} with a fresh token" if created else f"  config  {config_path}")
    shown = [str(r) for r in cfg.roots]
    print(f"  roots   {', '.join(shown[:4])}{f' (+{len(shown) - 4} more)' if len(shown) > 4 else ''}")
    # A root of `/` is a legitimate thing to want and an easy thing to end up with by accident,
    # and the difference matters enough to say out loud: with it, "the file jail" is a sentence
    # about nothing.
    if any(str(r) == "/" for r in cfg.roots):
        print("          (one of them is / — every file this user can read is reachable)")
    print(f"  resize  {cfg.resize_policy}")
    # Not fatal: files, documents and the machine page work without it, and refusing to
    # start would take those away over something half the screens do not need. But it is
    # said plainly, because the half that does need it is the reason most people are here.
    version = tmux_version()
    if version:
        print(f"  tmux    {version}, socket {sock.label()}")
    else:
        print(f"  tmux    NOT FOUND — no sessions and no terminals until it is installed")
        print(f"          (files, documents and the machine page work regardless)")
    print(f"  files   {'read-write (mkdir/rename/move/copy/delete)' if cfg.allow_write else 'read-only'}")
    print(f"  ports   {'proxy allowed, one port at a time' if cfg.allow_proxy else 'no proxying'}")
    for old in toolcopies.stale_copies():
        print(f"  OLD     {old['path']} — {old['why']}; link it: {old['fix']}")
    print()
    print(f"  open    {url_for(host, port, cfg)}")
    print("          (argus --qr prints a code to photograph)")
    if host in ("0.0.0.0", "::", ""):
        print(f"          (bound to {host}:{port} — reachable from the network; put it behind Tailscale)")
    # Flush explicitly: when the output is a log file rather than a terminal, the banner
    # would otherwise sit in the buffer until the server is stopped.
    print(flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="argus",
        description="Browse files and attach to tmux sessions from your phone",
    )
    # `--version` before anything else: it is the first thing anybody types at a program they
    # have just installed, the first thing an issue report is asked for, and the banner is no
    # substitute — that only appears once the server has started, which is exactly the case
    # where you cannot ask.
    made = build.read()
    parser.add_argument("--version", action="version",
                        version=f"argus {VERSION}" + (f" ({made['describe'] or made['short']}, {made['date'][:10]})" if made else ""))
    parser.add_argument("-c", "--config", type=Path, help="config file (created with a fresh token on first run)")
    parser.add_argument("-l", "--listen", help="override `listen`, e.g. 0.0.0.0:8080")
    parser.add_argument("--https", metavar="PORT",
                        help="also serve https on this port, with Argus's own certificate (`https_listen`; 0 = not this time). "
                             "Settings → Microphone and https keeps the choice")
    parser.add_argument("-r", "--root", action="append", default=[], type=Path, help="override `roots` (repeatable)")
    parser.add_argument(
        "--socket",
        help="drive a specific tmux server: socket name (-L), or socket path if it "
        "contains '/' (-S). Use a throwaway one when testing — a crashing tmux server "
        "takes every session on its socket down with it",
    )
    parser.add_argument(
        "--allow-write",
        action="store_true",
        help="permit mkdir/rename/move/copy/delete through the API. Off by default: a "
        "read-only viewer is a safe thing to leave listening on a network",
    )
    parser.add_argument(
        "--allow-proxy",
        action="store_true",
        help="permit reverse-proxying a local port through Argus, one port at a time and "
        "only after you open it. Off by default: a service on 127.0.0.1 is there on purpose",
    )
    parser.add_argument(
        "--mounts",
        action="store_true",
        help="add every real filesystem on the machine to the browsable roots",
    )
    parser.add_argument(
        "--drop-keep-days",
        type=int,
        metavar="N",
        help="delete files in the drop folder after N days, swept at startup and once a "
             "day. 0, the default, keeps them for ever",
    )
    parser.add_argument("--print-url", action="store_true", help="print the URL with the access token and exit")
    parser.add_argument(
        "--qr",
        nargs="?", const="one", choices=["one", "all"],
        help="print a QR code of the URL at the address to use (`address` in the config, else "
        "the machine's full name), and exit — `--qr all` for every address it answers on. "
        "Photograph it with a phone instead of typing 64 hex characters; a browser remembers "
        "the token per address, so keep to one",
    )
    args = parser.parse_args(argv)

    config_path = args.config or default_path()
    try:
        cfg, created = Config.load_or_create(config_path)
        if args.listen:
            cfg.listen = args.listen
        if args.https is not None:
            if not str(args.https).isdigit():
                raise ConfigError(f"--https takes a port: {args.https}")
            cfg.https_listen = f"{parse_listen(cfg.listen)[0]}:{args.https}" if int(args.https) else ""
        if args.root:
            cfg.roots = args.root
        if args.socket:
            cfg.tmux_socket = args.socket
        if args.allow_write:
            cfg.allow_write = True
        # `is not None`, so `--drop-keep-days 0` can turn off a sweep the config asks for.
        if args.drop_keep_days is not None:
            cfg.drop_keep_days = args.drop_keep_days
        if args.mounts:
            cfg.include_mounts = True
        if args.allow_proxy:
            cfg.allow_proxy = True
        if cfg.include_mounts:
            # Configured roots first: they are the ones the user cares about, and the
            # UI opens on the first.
            cfg.roots = cfg.roots + [m for m in mounts.discover() if m not in cfg.roots]
        cfg.validate()
        host, port = parse_listen(cfg.listen)
    except (ConfigError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    if args.print_url:
        print(url_for(host, port, cfg))
        # The https address beside it, by the machine's own name (the certificate names it, 127.0.0.1 is only here).
        if cfg.https_listen and not cfg.tls():
            name = (preferred_first(reachable_addresses(), cfg.address) or [host])[0]
            print(f"https://{name}:{parse_listen(cfg.https_listen)[1]}/#token={cfg.token}")
        return 0

    if args.qr:
        # The address to use, and only that one: a browser remembers the token per address, so
        # a code per address had a phone scanning again whichever one it opened. `--qr all` for
        # the others (on a network where the name does not resolve, say).
        every = preferred_first(reachable_addresses(), cfg.address) or [host]
        for address in (every if args.qr == "all" else every[:1]):
            scheme = "https" if cfg.tls() else "http"
            url = f"{scheme}://{address}:{port}/#token={cfg.token}"
            print(f"\n  {url}\n")
            print_qr(url)
        return 0

    # Before the app is built: the auth middleware takes this path at construction, because
    # it re-reads the file on every attempt so that revoking a device takes effect at once.
    cfg.devices_store = devices.default_store(config_path)
    cfg.journal_store = journal.default_store(config_path)
    cfg.proxied_store = proxy.default_store(config_path)

    try:
        app = create_app(cfg)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    # So the one setting the UI may change can be written back to the file it came from.
    app.state.config_path = config_path
    app.state.favourites = favourites.default_store(config_path)
    app.state.labels = labels.default_store(config_path)
    app.state.notes = cfg.notes_dir or notes.default_dir(config_path)
    app.state.resume = resume.Ledger(resume.default_store(config_path))
    app.state.backup = backup.settings_path(config_path)
    app.state.teams = teams.Director(config_path.parent / "teams.json", TeamIO(app))
    app.state.proposals = teams.Proposals(config_path.parent / "proposals.json")
    app.state.todo = todo.default_store(config_path)
    app.state.bookmarks = bookmarks.default_store(config_path)
    app.state.prefs = prefs.default_store(config_path)
    app.state.lang = config_path.parent / "lang"
    app.state.viewers = config_path.parent / "viewers"
    app.state.themes = config_path.parent / "themes"
    app.state.port = port
    app.state.host = host
    app.state.addresses = preferred_first(reachable_addresses(), cfg.address)
    banner(config_path, created, host, port, cfg, app.state.socket)
    # What can be started, and at which version, asked while nobody is waiting: otherwise the
    # first "New session" after a restart pays a login shell for the choices and another for
    # the versions. Here and not in the lifespan, so the tests do not start login shells.
    launch.warm(cfg)
    app.state.agents.always = True
    try:
        app.state.hooked_agents = wiring.ringing_agents(Path.home())
    except Exception:
        pass
    tls = cfg.tls()
    uvicorn.run(
        app,
        host=host,
        port=port,
        log_level="warning",
        ssl_certfile=str(tls[0]) if tls else None,
        ssl_keyfile=str(tls[1]) if tls else None,
        # Stopping used to take a minute and a half — the service's kill timeout, every
        # time. Not a hang: uvicorn's shutdown waits for open connections to end, and this
        # app is *made* of connections that never end. A terminal's WebSocket stays open as
        # long as the terminal is on screen, and the bell stream is by definition endless,
        # so "wait for the clients to finish" waits for people to close browser tabs.
        #
        # Three seconds, then it closes them itself. Nothing is lost by cutting a terminal's
        # socket: the tmux session it is attached to does not care, and the page reconnects
        # on its own — which is now the difference between a restart you wait out and one
        # you barely notice.
        timeout_graceful_shutdown=3,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
