"""Start an agent, in a folder, with its first instruction already typed.

Until now Argus attached to work somebody had already started from a shell, which made the
desk a window onto a job rather than the place a job begins — and on a phone, where there is
no shell, it meant you could watch and answer but never begin. This is the other half.

Nothing here is new capability. Argus already creates tmux sessions, already types into them
carefully (bracketed paste, the return as a separate write), and already knows which agent is
in a pane. What was missing was the composition, plus two things it could not know: **which
commands you would want to run**, and **when the thing it started is ready to be spoken to**.

The first is configuration, deliberately. On one machine `claude` is on the PATH; on another
it wants a `conda activate` first, or lives behind `nvm`, or is a wrapper script with three
flags. Argus does not guess and does not maintain a table of how everybody's tools are
installed: it runs the line you wrote, through your login shell, so whatever your shell knows
it knows too. What that buys in return is a real constraint — the API can only start a
launcher **by name from the config**, so this endpoint is not "run anything", even though the
terminal beside it has always been exactly that.

The second has a whole section below.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
from pathlib import Path
import time
from dataclasses import dataclass

from . import tmux

# What ships, for the three CLIs this app is mostly used with, plus a plain shell. They are a
# starting point rather than a claim: anything in the config replaces them wholesale.
SHIPPED = [
    {"name": "Claude Code", "command": "claude"},
    {"name": "Codex", "command": "codex"},
    {"name": "Gemini", "command": "gemini"},
    # Google's Antigravity CLI: where Gemini went for personal accounts (2026-12, "This client is no
    # longer supported for Gemini Code Assist for individuals … migrate to Antigravity").
    {"name": "Antigravity", "command": "agy"},
    {"name": "A shell", "command": ""},
]

# How long to wait for a launcher to settle before giving up on the waiting and seeding
# anyway, and how still the screen has to be to count as settled.
READY_TIMEOUT = 25.0
# 1.5 seconds of stillness, not 0.8 — measured against a launcher that prints a banner, thinks
# for a second, and prints again: at 0.8 the wait ended in the *middle* of its starting up,
# during the pause, which is the failure this whole thing exists to avoid. And a floor, because
# the first stillness of all is the one before the program has drawn anything at all.
QUIET_FOR = 1.5
NEVER_BEFORE = 1.2
LOOK_EVERY = 0.15


@dataclass
class Launcher:
    name: str
    command: str

    @property
    def available(self) -> bool | None:
        """Whether this one can be found, asked the way it will be used.

        See `probe()` for why it is a login shell and not `shutil.which`, and for why asking
        about several at once matters.
        """
        line = self.command.strip()
        if not line:
            return True                      # a plain shell is always there
        if unknowable(line):
            return None
        return probe([line.split()[0]]).get(line.split()[0])


def login_shell() -> str:
    """The user's own shell, asked of the system when the environment does not say.

    A server started by systemd has no `SHELL`, so falling back to `/bin/sh` meant asking a
    shell that reads none of your profile whether `claude` exists — and being told no, on a
    machine where it plainly does. `/etc/passwd` knows what the environment forgot.
    """
    said = os.environ.get("SHELL")
    if said:
        return said
    try:
        import pwd
        return pwd.getpwuid(os.getuid()).pw_shell or "/bin/sh"
    except (ImportError, KeyError, OSError):
        return "/bin/sh"


def unknowable(line: str) -> bool:
    """A shell line is not a program, and claiming to have checked the PATH for one would be a
    guess dressed as a fact."""
    return any(ch in line for ch in "|&;<>$(`")


# What was found, and when. A login shell costs the better part of a second on the machine this
# was written on, and the answer changes about as often as somebody installs a tool.
_seen: dict[str, tuple[float, bool]] = {}
REMEMBER_FOR = 60.0
# "Not here" is believed for much less. A program can be missing for a moment — Claude Code
# replaces its own binary when it updates, and on 2026-10-01 it did so in the same two seconds
# as Argus started and asked: Claude Code was greyed out as "not here", on the machine it was
# running on, for as long as the answer was remembered. A miss is asked again, and waited for,
# after a few seconds; a find is still remembered for a minute.
MISSING_FOR = 5.0

# What is being asked again right now, so a second box opening during the refresh does not start
# a second shell for the same question.
_refreshing: set[tuple[str, str]] = set()
_refreshing_lock = threading.Lock()


def _later(kind: str, words: list[str], ask) -> None:
    """Ask again in the background, and answer from what is already known meanwhile.

    The cache used to be a wall: fresh for a minute, and after that the next box to open waited
    the whole login shell again — 0.85s for the choices, 1.75s for the versions, measured. Which
    tools are installed changes about as often as somebody installs one, so the answer from a
    minute ago is almost always the answer, and the box can have it at once. Only a word never
    asked about waits.
    """
    with _refreshing_lock:
        todo = [w for w in words if (kind, w) not in _refreshing]
        _refreshing.update((kind, w) for w in todo)
    if not todo:
        return

    def run() -> None:
        try:
            ask(todo)
        finally:
            with _refreshing_lock:
                _refreshing.difference_update((kind, w) for w in todo)

    threading.Thread(target=run, name=f"argus-{kind}", daemon=True).start()


def warm(cfg) -> None:
    """Ask everything once, at startup, in the background — so the first box is not the slow one."""
    threading.Thread(target=describe, args=(cfg, True), name="argus-warm", daemon=True).start()


def probe(firsts: list[str]) -> dict[str, bool]:
    """Which of these words the login shell can find — **all of them in one shell**.

    Two measurements are behind this.

    `shutil.which` was the obvious way and it was wrong in the commonest case there is: a server
    started by systemd has a minimal PATH, so `claude` was reported as missing on the very
    machine it works on, because what puts it on the PATH is a shell profile. The question has to
    be asked in the environment the answer will be used in.

    And then asking it four times cost four shells: `/api/launchers` took **2.9 seconds**, which
    is a button that appears to do nothing and then, later, does something. One shell asks about
    the lot in a single pass, which is 0.9s once — and, past the first time, never on the way to
    an answer: a stale one is returned and refreshed behind it (`_later`).
    """
    now = time.monotonic()
    answer: dict[str, bool] = {}
    ask: list[str] = []
    stale: list[str] = []
    for word in firsts:
        got = _seen.get(word)
        if got and not got[1] and now - got[0] >= MISSING_FOR:
            ask.append(word)                 # a miss is not worth handing back: ask again now
        elif got:
            answer[word] = got[1]
            if now - got[0] >= REMEMBER_FOR:
                stale.append(word)
        else:
            ask.append(word)
    if stale:
        _later("probe", stale, _ask_probe)
    if ask:
        answer.update(_ask_probe(ask))
    return answer


def _ask_probe(ask: list[str]) -> dict[str, bool]:
    """The login shell itself, for these words; what it says is remembered in `_seen`."""
    now = time.monotonic()
    answer: dict[str, bool] = {}
    script = (
        'for c in ' + " ".join(shell_quote(w) for w in ask) + '; do '
        'if command -v "$c" >/dev/null 2>&1; then printf "%s\t1\n" "$c"; '
        'else printf "%s\t0\n" "$c"; fi; done'
    )
    shell = login_shell()
    found: dict[str, bool] = {}
    try:
        done = subprocess.run([shell, "-l", "-c", script], capture_output=True, text=True, timeout=15)
        if done.returncode == 0:
            for line in done.stdout.splitlines():
                word, _, flag = line.partition("\t")
                if word:
                    found[word] = flag.strip() == "1"
    except (OSError, subprocess.SubprocessError):
        pass
    for word in ask:
        # No answer from the shell — a profile that hung, a shell that is not there — falls back
        # to the plainer question rather than to a shrug.
        got = found.get(word, shutil.which(word) is not None)
        _seen[word] = (now, got)
        answer[word] = got
    return answer


# What each command says about itself, and when it was asked. Ten minutes: a version changes
# when somebody upgrades a tool, which is not something to re-measure every time a box opens.
_versions: dict[str, tuple[float, str]] = {}
VERSION_REMEMBER_FOR = 600.0


def versions(firsts: list[str]) -> dict[str, str]:
    """`--version` for each of these, in one login shell.

    Asked **separately from whether they exist**, and that split is the whole design. Finding out
    a word is on the PATH costs nothing; running three programs to ask their version costs 1.8
    seconds here, because each is a node process starting cold. Folded into the first question it
    would have put that back onto the box that just stopped being slow — so the box appears with
    its choices, and the versions arrive a beat later and fill themselves in.

    `< /dev/null` on each, because a program that decides to ask something instead of answering
    would otherwise hold the shell until the timeout.
    """
    now = time.monotonic()
    answer: dict[str, str] = {}
    ask: list[str] = []
    stale: list[str] = []
    for word in firsts:
        got = _versions.get(word)
        if got:
            answer[word] = got[1]
            if now - got[0] >= VERSION_REMEMBER_FOR:
                stale.append(word)
        else:
            ask.append(word)
    if stale:
        _later("versions", stale, _ask_versions)
    if ask:
        answer.update(_ask_versions(ask))
    return answer


def _ask_versions(ask: list[str]) -> dict[str, str]:
    """`--version` for these, in one login shell; what they say is remembered in `_versions`."""
    now = time.monotonic()
    answer: dict[str, str] = {}
    script = "; ".join(
        f'printf "%s\\t" {shell_quote(w)}; {shell_quote(w)} --version </dev/null 2>/dev/null | head -1 || printf "\\n"'
        for w in ask
    )
    shell = login_shell()
    said: dict[str, str] = {}
    try:
        done = subprocess.run([shell, "-l", "-c", script], capture_output=True, text=True, timeout=25)
        for line in done.stdout.splitlines():
            word, _, rest = line.partition("\t")
            if word and rest.strip():
                # "2.1.235 (Claude Code)" and "codex-cli 0.147.0" are both what a tool chose to
                # say. Passed through rather than parsed: a version scraper that guesses wrong is
                # worse than one that quotes.
                said[word] = rest.strip()[:60]
    except (OSError, subprocess.SubprocessError):
        pass
    for word in ask:
        _versions[word] = (now, said.get(word, ""))
        answer[word] = said.get(word, "")
    return answer


def describe(cfg, with_versions: bool = False) -> list[dict]:
    """The list a browser is given: name, command, and whether it is really here.

    Built in one go so the shell is started once for every launcher rather than once each.
    """
    ones = configured(cfg)
    firsts = [one.command.strip().split()[0] for one in ones
              if one.command.strip() and not unknowable(one.command)]
    known = probe(firsts) if firsts else {}
    told = versions([w for w in firsts if known.get(w)]) if (with_versions and firsts) else {}
    out = []
    for one in ones:
        line = one.command.strip()
        if not line:
            available: bool | None = True
        elif unknowable(line):
            available = None
        else:
            available = known.get(line.split()[0])
        first = line.split()[0] if line and not unknowable(line) else ""
        out.append({"name": one.name, "command": one.command, "available": available,
                    "version": told.get(first) or None})
    if with_versions:
        # The options an agent takes, from its own --help: with the versions, because it is the
        # same kind of question at the same price, and remembered per version (agentflags.py).
        from . import agentflags
        from concurrent.futures import ThreadPoolExecutor
        wanted = [(row, agentflags.program_of(row["command"])) for row in out
                  if row["available"] and agentflags.agent_of(row["command"])]
        with ThreadPoolExecutor(max_workers=4) as pool:
            helps = list(pool.map(lambda rp: agentflags.help_of(rp[1], told.get(rp[1], "")), wanted))
        for (row, _program), text in zip(wanted, helps):
            row["agent"] = agentflags.agent_of(row["command"])
            row["options"] = agentflags.options_for(row["command"], text)
    return out


def configured(cfg) -> list[Launcher]:
    raw = getattr(cfg, "launchers", None) or SHIPPED
    out = []
    for one in raw:
        name = str(one.get("name", "")).strip()
        if name:
            out.append(Launcher(name=name, command=str(one.get("command", "") or "")))
    return out


def named(cfg, name: str) -> Launcher | None:
    return next((x for x in configured(cfg) if x.name == name), None)


def wrap(command: str) -> str | None:
    """The shell line tmux is asked to run, or None for a plain shell.

    Two decisions in one line of shell.

    **Through the login shell**, because "it is on my PATH" usually means "my shell profile
    puts it there": a bare `execvp` of `claude` fails on the machine where conda, nvm or a
    module system is what makes `claude` a word at all.

    **And a shell afterwards.** When a session's command exits, tmux ends the session — so an
    agent that finishes, or crashes, would take its own scrollback with it, and what you would
    find is a window marked gone where the answer used to be. Dropping into a shell keeps the
    pane, its history, and the folder you were in.
    """
    line = command.strip()
    if not line:
        return None
    return f'{wait_for(line)}{line}; exec "${{SHELL:-sh}}"'


WAIT_FOR_PROGRAM = 10        # seconds a session waits for its program to be there


def wait_for(line: str) -> str:
    """A pause, in shell, until the program is there — at most WAIT_FOR_PROGRAM seconds.

    Measured on 2026-10-01: every running Claude Code checks for updates, sees that it is older
    than what is installed, and runs `npm install --global` of the version that is *already*
    installed — with fifteen of them open, about every thirty seconds. Each install takes the
    package away and puts it back, and a session started in those two seconds died with
    `claude: command not found` on the machine it was installed on. So the line waits a moment
    for it; a program that really is not there fails exactly as before, ten seconds later.
    """
    from .agentflags import program_of
    program = program_of(line)
    if not program or not re.fullmatch(r"[A-Za-z0-9._/+-]+", program):
        return ""
    q = shell_quote(program)
    return (f"i=0; while ! command -v {q} >/dev/null 2>&1 && [ $i -lt {WAIT_FOR_PROGRAM * 2} ]; "
            f"do sleep 0.5; i=$((i+1)); done; ")


# argus-say, argus-mcp, argus-bell: the tools beside this copy of Argus.
TOOLS = Path(__file__).resolve().parent.parent / "tools"


def pane_command(name: str, folder: str | None, command: str) -> list[str]:
    """What a pane runs to start `command`: [] for a bare shell, else `sh -c …` around the line."""
    line = wrap(command)
    if not line:
        # A bare shell: tmux's own, unless there is a folder to go to — Ubuntu 26.04's tmux 3.6
        # started it in the server's directory despite -c (CI, 2026-11-02), so it goes there itself.
        if folder:
            return ["sh", "-c", f'cd {shell_quote(folder)} 2>/dev/null; exec "${{SHELL:-/bin/sh}}" -l']
        return []
    # What runs here knows its session, and finds `argus-say`: set after the login profile
    # (which may rebuild PATH), for the program and everything it starts — an agent in a
    # team reports with `argus-say turn`, and an Argus run from a checkout has no
    # `argus-say` on the PATH otherwise (seen on a real team, 2026-10-07).
    line = (f"export ARGUS_SESSION={shell_quote(name)}; "
            f"export PATH={shell_quote(str(TOOLS))}:\"$PATH\"; {line}")
    # And in the folder, said again after the login profile: Ubuntu 26.04's tmux 3.6 started a
    # session in the server's own directory despite -c (seen on CI, 2026-10-31), and a
    # profile may move too. An agent started anywhere else works on the wrong files.
    if folder:
        line = f"cd {shell_quote(folder)} 2>/dev/null; {line}"
    # The user's shell, told to log in, so profiles are read. `-c` takes the whole line,
    # which is why a launcher may be `conda activate x && claude` rather than a bare word.
    return ["sh", "-c", f'exec "${{SHELL:-/bin/sh}}" -l -c {shell_quote(line)}']


# Called with (program, folder) just before an agent is started or restarted: `main` points it at
# trust.py, so the agent does not stop at "do you trust this folder?". None in the tests' apps.
before_start = None


def _before(folder: str | None, command: str) -> None:
    if before_start and folder and command:
        from .agentflags import program_of
        try:
            before_start(program_of(command), folder)
        except Exception:                      # noqa: BLE001 — never a reason not to start it
            pass


def start(sock: tmux.Socket, name: str, folder: str | None, command: str) -> None:
    _before(folder, command)
    argv = ["tmux", *sock.args(), "new-session", "-d", "-s", name]
    if folder:
        argv += ["-c", folder]
    tmux.run(argv + pane_command(name, folder, command))


def respawn(sock: tmux.Socket, name: str, folder: str | None, command: str) -> None:
    """The same session, its program ended and `command` started in its place — exactly as `start`
    would start it: the login shell, the folder, Argus's tools on the PATH. The session, its
    window, its place on every desk stay; only what runs in its pane is new."""
    _before(folder, command)
    argv = ["tmux", *sock.args(), "respawn-pane", "-k", "-t", f"={name}:"]
    if folder:
        argv += ["-c", folder]
    tmux.run(argv + pane_command(name, folder, command))


def shell_quote(s: str) -> str:
    return "'" + s.replace("'", "'\\''") + "'"


def _pulse(sock: tmux.Socket, session: str) -> str | None:
    """A cheap fingerprint of what the pane looks like right now.

    Deliberately not `capture-pane`: reading a pane's text is both far more than is needed here
    and, on at least one tmux this was tested against, a way to take the whole server down. The
    cursor's position and the length of the history say *that* the screen is changing, which is
    the only question being asked — and they cost one `display-message`.

    The target is `=name:` and the trailing colon is not a typo. `=name` addresses a *session*
    exactly; as a *pane* target tmux does not accept it — and it does not say so either, it
    answers success with an empty line. Measured: this function looked like it was working, the
    empty answer never changed, and "the screen has been still for a second and a half" was a
    reading of nothing at all. The colon makes it the active pane of that session.
    """
    try:
        done = subprocess.run(
            ["tmux", *sock.args(), "display-message", "-p", "-t", f"={session}:",
             "#{cursor_x} #{cursor_y} #{history_size} #{pane_current_command}"],
            capture_output=True, text=True, timeout=4,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    said = done.stdout.strip()
    # An empty answer is a target that resolved to nothing, not a still screen. Saying so is
    # what stops the caller from mistaking silence for readiness.
    return said if done.returncode == 0 and said else None


def pane_of(sock: tmux.Socket, session: str) -> str | None:
    """The session's active pane, by id.

    `=name` is how you address a session exactly, and it is *not* how you address a pane:
    `paste-buffer -t =name` answers "can't find pane", which is what the first run of this
    said. `=name:` is, and a `%12` read back from it is unambiguous and cannot prefix-match
    the wrong thing either.
    """
    try:
        done = subprocess.run(
            ["tmux", *sock.args(), "display-message", "-p", "-t", f"={session}:", "#{pane_id}"],
            capture_output=True, text=True, timeout=4,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    got = done.stdout.strip()
    return got if done.returncode == 0 and got.startswith("%") else None


def wait_until_settled(sock: tmux.Socket, session: str,
                       timeout: float = READY_TIMEOUT, quiet: float = QUIET_FOR) -> bool:
    """Wait for the thing that just started to stop drawing.

    This is the hard half of the whole feature, and the reason it is done this way is worth
    writing down.

    An agent does not become ready when its process starts. It prints a banner, works out what
    is in the folder, and very often asks something first — *do you trust the files here?* Text
    delivered into the middle of that lands in the wrong place: at best it is ignored, at worst
    it answers a question you did not read.

    Three ways to know, and only one of them survives contact with next month:

    - **A marker per agent** — "Claude is ready when line X appears" — is precise and rots at
      their next release. This app has been burnt by exactly that kind of table before.
    - **A fixed sleep** is a guess that is too short on a cold cache and too long always.
    - **Stillness** is neither clever nor precise, but it is true of every program there is:
      when a thing has finished starting, it stops writing. So: poll something cheap, and call
      it ready when it has not changed for `quiet` seconds.

    Returns False if the timeout ran out with the screen still moving, and the caller decides
    what to do about it — here, typing the prompt anyway but never pressing return.
    """
    began = time.monotonic()
    last, still_since = None, None
    # Still is only ready once it has *moved*. A pane nothing has drawn in yet is still too —
    # and on a loaded machine (load average 78, measured) the login shell alone takes longer
    # than `quiet` to start, so an empty pane read as "finished starting" before the agent had
    # begun, and the prompt went into a shell still reading its profile.
    moved = False
    # The screen as it was while tmux still named the pane's command `tmux` — the instant before
    # its program is exec'd (tmux 3.6). That name becoming the shell is not drawing (it settled a
    # pane at 1.7 s, on CI), but the screen changing from what it was then is.
    before = None
    deadline = began + timeout
    while time.monotonic() < deadline:
        now = _pulse(sock, session)
        if now is None:
            return False
        screen, _, command = now.rpartition(" ")
        if command == "tmux":
            before = screen
            time.sleep(LOOK_EVERY)
            continue
        if now != last:
            moved = moved or last is not None or (before is not None and screen != before)
            last, still_since = now, time.monotonic()
        elif (moved and still_since and time.monotonic() - still_since >= quiet
              and time.monotonic() - began >= NEVER_BEFORE):
            return True
        time.sleep(LOOK_EVERY)
    return False


def seed(sock: tmux.Socket, session: str, text: str, press_return: bool, pause: float = 0.5) -> None:
    """Put the first instruction in, the same way the browser does it.

    Through a paste buffer with `-p`, which is tmux's bracketed paste: an input box that reads
    *writes* rather than lines treats everything arriving in one read as part of the paste, so
    a newline sent along with the text lands inside the box and the prompt sits there, typed
    and unsent. That was a bug in this app for a fortnight; the fix is the same here.

    And the return is a separate write, a moment later, for the same reason.
    """
    if not text:
        return
    pane = pane_of(sock, session)
    if not pane:
        raise tmux.TmuxError(f"{session} has no pane to type into")
    buf = "argus-seed"
    tmux.run(["tmux", *sock.args(), "set-buffer", "-b", buf, "--", text])
    tmux.run(["tmux", *sock.args(), "paste-buffer", "-b", buf, "-t", pane, "-d", "-p"])
    if press_return:
        time.sleep(max(0.0, pause))
        tmux.run(["tmux", *sock.args(), "send-keys", "-t", pane, "Enter"])


SAFE_BRANCH = re.compile(r"^[A-Za-z0-9._/-]{1,80}$")


def check_branch(name: str) -> str:
    """A branch name that git will take and a shell will not misread."""
    name = (name or "").strip()
    if not name:
        raise ValueError("a worktree needs a branch name")
    if not SAFE_BRANCH.match(name):
        raise ValueError("a branch name here may only have letters, digits, . _ - and /")
    if name.startswith("-") or ".." in name or name.endswith("/") or name.endswith(".lock"):
        raise ValueError(f"git will not accept {name!r} as a branch name")
    return name
