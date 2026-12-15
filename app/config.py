"""Configuration: one YAML file, created with a fresh token on first run."""

from __future__ import annotations

import os
import re
import secrets
from dataclasses import dataclass, field
from pathlib import Path

import yaml

DEFAULT_LISTEN = "127.0.0.1:8080"
DEFAULT_MAX_PREVIEW = 2 * 1024 * 1024
RESIZE_POLICIES = ("adapt", "preserve", "auto")
# The kinds `viewers.max_bytes` may name — every category `read_file` treats differently,
# plus `default` for everything that falls into none of them (plain text, unrecognised
# binary). Kept here rather than worked out from files.py, which this module must not
# import: a config file is validated before anything about how a file is served exists.
VIEWER_KINDS = ("default", "image", "pdf", "mesh", "spreadsheet", "document")
# What an extension in `viewers.force` may be told it actually is.
FORCE_KINDS = ("pdf", "stl", "step", "spreadsheet", "text")
NOTIFY_REASONS = ("asking", "done", "failed", "note")
# A runnable's name becomes a tmux session name and appears in a URL path, so it is kept to
# the characters that are unambiguous in both.
RUNNABLE_NAME = re.compile(r"[A-Za-z0-9._-]{1,64}")


class ConfigError(Exception):
    """The config exists but cannot be used as written."""


def home() -> Path:
    return Path(os.environ.get("HOME") or "/")


def generate_token() -> str:
    """32 random bytes, hex-encoded: URL-safe by construction, so it drops straight
    into the ``?token=`` query string the WebSocket and download links need."""
    return secrets.token_hex(32)


def default_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME")
    root = Path(base) if base else home() / ".config"
    return root / "argus" / "config.yaml"


def _drop_dir(raw: dict) -> Path | None:
    """Three different answers, so it is read by hand rather than with `.get(k, default)`.

    Absent means the default, which is what every config written before drops existed says.
    A path means that path — with `~` expanded, because this is a line somebody typed, and
    relative to the first root if it is relative. And an *empty* one is a decision: no
    folder, and a session refuses what is dropped on it.
    """
    if "drop_dir" not in raw:
        return Path("argus-drops")
    written = str(raw.get("drop_dir") or "").strip()
    return Path(os.path.expanduser(written)) if written else None


def _viewers(raw: dict) -> dict:
    """`viewers.max_bytes` (kind -> a size in bytes) and `viewers.force` (extension -> a
    kind), normalised enough that `validate` can check values rather than shapes: a leading
    dot on an extension is forgiven, since `.dat` is what is actually on the file and `dat`
    is what every other place here already strips it down to."""
    v = raw.get("viewers")
    if not isinstance(v, dict):
        return {}
    out: dict = {}
    if isinstance(v.get("max_bytes"), dict):
        out["max_bytes"] = {str(k): x for k, x in v["max_bytes"].items()}
    if isinstance(v.get("force"), dict):
        out["force"] = {str(k).lstrip("."): str(x) for k, x in v["force"].items()}
    return out


@dataclass
class Config:
    token: str
    roots: list[Path]
    listen: str = DEFAULT_LISTEN
    # What happens to the tmux window size when the phone attaches to a session someone
    # else is already on. `adapt` resizes the window to the phone (what plain `tmux
    # attach` does); `preserve` attaches with `-f ignore-size`, so other clients keep
    # their geometry and the phone sees a cropped viewport onto the larger grid.
    #
    # tmux has no per-client sizing, and grouped sessions do not change that — they
    # share the windows, so they share the size. Whether our client's size counts at
    # all is the only real lever.
    resize_policy: str = "adapt"
    max_preview_bytes: int = DEFAULT_MAX_PREVIEW
    # Per-kind overrides of the line above, and per-extension overrides of *what kind a
    # file is treated as* — empty by default, because one global cap and a guess from the
    # name are the right answer until something concrete says otherwise: a lab whose PDFs
    # run past the default cap, a report generated with an extension that does not say
    # what it actually is.
    #
    # {"max_bytes": {"pdf": 31457280, "default": 2097152}, "force": {"dat": "pdf"}}
    # See VIEWER_KINDS and FORCE_KINDS for what each half may name.
    viewers: dict = field(default_factory=dict)
    # Which tmux server to drive: a socket name (`-L`) or, with a `/`, a socket path
    # (`-S`). Unset means tmux's default socket — the sessions you already have open.
    # Set it to something disposable when testing: a tmux server can and does crash,
    # and it takes every session on that socket with it.
    tmux_socket: str | None = None
    # Mutating file operations (mkdir/rename/move/copy/delete) are refused unless this is
    # on. A read-only viewer is a safe thing to leave listening on a network; a file
    # manager reachable with one token is a different proposition, so it is a decision
    # you make on purpose.
    allow_write: bool = False
    # Add every real filesystem on the machine to `roots`. A workstation's data is rarely
    # all under $HOME — here it is spread across /mnt/data, /mnt/backup and so on.
    include_mounts: bool = False
    # Reverse-proxying a port makes a service someone deliberately bound to 127.0.0.1
    # reachable by anyone holding the token. Off unless asked for, and then still one
    # port at a time.
    allow_proxy: bool = False
    # The one address to reach Argus by, from another device: the QR code (--qr and the in-app
    # "Open on another device") and the invite to move there use it.
    # A browser remembers the token per address — the IP, the short name and the full name are
    # three sites to it, each asking for the token on its own — so one address is the way to be
    # remembered. Empty: the machine's full name, else its short name, else its first IP.
    address: str = ""
    # Whether the System screen may offer to ask a stranger what this machine's public address
    # is. Nothing happens without a press and the button names who it will ask, but a machine
    # that has to be able to promise it never speaks to anybody unasked can remove the offer.
    ask_outside: bool = True
    # Cap on a single uploaded file. 0 means no cap; the default keeps a stray drag of
    # something enormous from filling a disk that is already at 94%.
    max_upload_bytes: int = 2 * 1024 * 1024 * 1024
    # Where Notes keeps its notes; empty: `notes` beside the config (notes.py).
    notes_dir: Path | None = None
    # Where a file dropped onto a session lands. A terminal is not a folder: the drop has to
    # go somewhere nobody chose, and it has to be the *same* somewhere every time, or the
    # absolute path handed back means nothing tomorrow.
    #
    # Relative — as the default is — means inside the first root, which is where the file
    # browser opens and so is already "here" as far as this server is concerned. That is what
    # makes the default safe on a machine whose roots are `/data` and not the home directory:
    # it is inside the jail by construction rather than by luck, and a dropped file has to be
    # readable afterwards or it has been thrown away. An absolute path is taken as written and
    # checked against the roots at startup. An empty one means a session takes no drops.
    #
    # Made the first time something is dropped and never before. Nothing is ever removed from
    # it: deciding on your behalf which of your files have expired is not a thing to do
    # quietly.
    drop_dir: Path | None = Path("argus-drops")
    # How long a dropped file is kept, in days. 0 — the default — means for ever, because
    # deciding on your behalf which of somebody's files have expired is not a thing to do
    # quietly, and a path handed to an agent yesterday has to still resolve today. Set it and
    # the folder is swept when the server starts and once a day after that: files only, by
    # when they were last written, and nothing anywhere else.
    drop_keep_days: int = 0
    # What "start an agent" may start, by name. Empty means the shipped list — Claude Code,
    # Codex, Gemini and a plain shell — which is a starting point rather than a claim about
    # your machine: put your own here and yours are the only ones there are. A command is a
    # shell line run through your login shell, so `conda activate x && claude` is a valid
    # entry and Argus never has to know how your tools are installed.
    #
    # It is also the constraint that makes the endpoint safe to have: it can start a launcher
    # *by name from this list* and nothing else. The terminal beside it has always been able
    # to run anything; this cannot.
    launchers: list[dict] = field(default_factory=list)
    # Tokens that may ask what is happening here and nothing else: no shell, no files, no
    # writes, no proxy. A board watching several machines holds one of these per machine,
    # so losing the board loses a list of session names rather than every box it can see.
    watchers: list[dict] = field(default_factory=list)
    # Keys for the agents that run *on this machine*, in the sessions Argus watches. Each is
    # {name, token}, and what one may do is a fixed short list — see `AGENT_ROUTES` in auth.py.
    #
    # An agent here can already read this file: it runs as you. So this is not about granting
    # access, it is about the shape of the access it takes — a key that cannot delete a file,
    # kill a session, expose a port, mint a token or stop the server, and that shows up in the
    # journal under its own name so you can read what your agents said to each other.
    agents: list[dict] = field(default_factory=list)
    # Actions an agent may have done without asking you first (app/consent.py ACTIONS): by
    # default none — each request is put to you as Do it / No. Starting agents with no questions
    # at all is asked whatever this says.
    agents_without_asking: list[str] = field(default_factory=list)
    # The brakes on starting things and passing sentences around, per minute. Not security —
    # the launcher list is that — but the difference between a fan-out and a runaway loop.
    launches_a_minute: int = 12
    relay_a_minute: int = 30
    # Things a board is allowed to start and stop here, listed by hand.
    #
    # A watcher token is meant to be worth almost nothing: a board holds one per machine in
    # a file, and the board's own token is in the storage of every browser that has opened
    # it. So no command ever arrives in a request. Instead each entry names a session and
    # says what to run in it, and a board may only ask for one of these names — the worst
    # anything holding that key can do is start or stop something you wrote down.
    #
    # {name, run, cwd}. Stopping means killing that session, and only a session named here
    # can be killed, so a board can never touch the work you did not list.
    runnable: list[dict] = field(default_factory=list)
    # Ask github.com once a day whether a newer tag exists. It sends nothing — not even
    # which version is running — and it never updates anything. Off is a supported answer.
    check_releases: bool = True
    # Serve the app's JavaScript minified, made on the fly by esbuild when it is installed
    # (app/minify.py): half the bytes, half the reading. The files on disk stay as written.
    minify: bool = True
    # Optional delivery to an ntfy server, for the case an open browser cannot cover: the
    # phone is locked or the tab has been closed. The topic is effectively a password on a
    # public ntfy server, so the generated config leaves this empty and the documentation
    # tells people to use an unguessable one or a self-hosted authenticated server.
    # {server, topic, token, on}; token and on are optional.
    ntfy: dict = field(default_factory=dict)
    # Where this machine announces itself, for a board it cannot be reached *from*.
    # {url, token, name, reach, every}. Empty means it announces itself nowhere, which is
    # the default: a machine that phones a board you did not set up is a surprise.
    report_to: dict = field(default_factory=dict)
    # Whether the board this machine announces itself to may also ask it to start and stop
    # things, in the reply to that announcement. Off by default and deliberately separate
    # from `report_to`: telling a board what you are doing is not agreeing to take orders
    # from it, and the two decisions belong to different people often enough to matter.
    #
    # Even on, the answer is bounded by `runnable`: a reply can name one of those and nothing
    # else. There is no path by which a command reaches this machine.
    obey_board: bool = False
    # Whether the board may also stop this Argus, over that same reply. Separate again, and
    # for the sharpest reason on this page: it is the only instruction that cannot be
    # reversed from the board, because afterwards there is nothing there to ask.
    board_may_stop_argus: bool = False
    tls_cert: Path | None = None
    tls_key: Path | None = None
    # A second address, in https with a certificate of Argus's own authority (app/certs.py), beside
    # `listen`: "0.0.0.0:8443", or empty for none. Turned on from Settings → Microphone and https.
    https_listen: str = ""
    # Set from the config path before the app is built. Per-device tokens live beside the
    # config in a file this program owns, rather than inside a file the reader hand-edits and
    # fills with comments that a YAML round-trip would erase.
    devices_store: Path | None = None
    todo_store: Path | None = None
    bookmarks_store: Path | None = None
    # What the browser remembers, kept here so it is the same from every device.
    prefs_store: Path | None = None
    # Where the record of what was done here is appended. Beside the config, same reasoning.
    journal_store: Path | None = None
    # Which ports were open for proxying, so a restart is not the same as closing every
    # one of them. `allow_proxy` still gates all of it; this only remembers a decision
    # that was already made, the same as favourites or the browser's own preferences.
    proxied_store: Path | None = None

    def attach_flags(self) -> list[str]:
        """Extra arguments for ``tmux attach-session``. `auto` is decided per attach,
        in term.py, since it depends on who else is already there."""
        return ["-f", "ignore-size"] if self.resize_policy == "preserve" else []

    def drops(self) -> Path | None:
        """The folder a file dropped on a session lands in, or None if drops are refused."""
        if not self.drop_dir or not self.roots:
            return None
        return self.drop_dir if self.drop_dir.is_absolute() else self.roots[0] / self.drop_dir

    def preview_limit(self, kind: str) -> int:
        """The size cap for this kind of file: an override if `viewers.max_bytes` sets
        one, that section's own `default` if it sets one instead, and `max_preview_bytes`
        — the setting from before any of this existed — if neither does."""
        by_kind = self.viewers.get("max_bytes") or {}
        if kind in by_kind:
            return int(by_kind[kind])
        if "default" in by_kind:
            return int(by_kind["default"])
        return self.max_preview_bytes

    def viewer_force(self, suffix: str) -> str | None:
        """What this extension is to be treated as, overriding the guess from its name —
        or None, the ordinary case. `suffix` may carry its leading dot or not."""
        return (self.viewers.get("force") or {}).get(suffix.lstrip("."))

    def tls(self) -> tuple[Path, Path] | None:
        if self.tls_cert and self.tls_key:
            return self.tls_cert, self.tls_key
        return None

    def validate(self) -> None:
        if not self.token.strip():
            raise ConfigError("`token` is empty — refusing to start without authentication")
        if len(self.token) < 16:
            raise ConfigError("`token` is shorter than 16 characters — pick something unguessable")
        if self.report_to:
            for needed in ("url", "token"):
                if not str(self.report_to.get(needed) or "").strip():
                    raise ConfigError(f"`report_to` needs a {needed}")
            if not str(self.report_to["url"]).startswith(("http://", "https://")):
                raise ConfigError("`report_to.url` must start with http:// or https://")
        if self.ntfy:
            server = str(self.ntfy.get("server") or "https://ntfy.sh")
            topic = str(self.ntfy.get("topic") or "").strip()
            if not server.startswith(("http://", "https://")):
                raise ConfigError("`ntfy.server` must start with http:// or https://")
            if not topic or any(c.isspace() for c in topic) or len(topic) > 128:
                raise ConfigError("`ntfy.topic` must be 1–128 characters without spaces")
            events = self.ntfy.get("on", ["asking", "failed", "done"])
            if not isinstance(events, list) or any(x not in NOTIFY_REASONS for x in events):
                raise ConfigError(f"`ntfy.on` may only contain {', '.join(NOTIFY_REASONS)}")
        for w in self.watchers:
            if len(w["token"]) < 16:
                raise ConfigError(
                    f"the watcher token for {w['name']!r} is shorter than 16 characters"
                )
            if w["token"] == self.token:
                # Otherwise the weak key is the strong one and the whole point is lost.
                raise ConfigError(
                    f"the watcher token for {w['name']!r} is the same as the main token"
                )
        seen_runnable = set()
        for r in self.runnable:
            if not r["run"]:
                raise ConfigError(f"the runnable {r['name']!r} has nothing to run")
            if r["name"] == "argus":
                raise ConfigError(
                    "`argus` is reserved: a board uses that name for the server itself, so a "
                    "runnable called it could never be reached"
                )
            if r["name"] in seen_runnable:
                raise ConfigError(f"two runnables are both called {r['name']!r}")
            seen_runnable.add(r["name"])
            # The name becomes a tmux session name, and tmux is particular about those.
            if not RUNNABLE_NAME.fullmatch(r["name"]):
                raise ConfigError(
                    f"the runnable name {r['name']!r} may only hold letters, digits, "
                    "dots, dashes and underscores"
                )
        if self.obey_board and not self.runnable and not self.board_may_stop_argus:
            raise ConfigError(
                "`obey_board` is on but there is nothing to obey — add `runnable` entries, or "
                "`board_may_stop_argus: true` if stopping the server is the whole point"
            )
        if self.board_may_stop_argus and not self.obey_board:
            raise ConfigError(
                "`board_may_stop_argus` is on but `obey_board` is not — it would never be read"
            )
        if self.obey_board and not self.report_to:
            raise ConfigError("`obey_board` is on but this machine announces itself nowhere")
        # `may_stop_argus` used to require `may_run`, which read as a tidy hierarchy and was
        # a dead end in practice: a machine with nothing worth publishing as `runnable` could
        # not be granted "stop the server" at all, because `may_run` with an empty list is
        # refused. Stopping the server is not running something. They are separate now.
        if any(w.get("may_run") for w in self.watchers) and not self.runnable:
            raise ConfigError(
                "a watcher is allowed to run things but `runnable` is empty — it would have "
                "nothing it could ask for"
            )
        if not self.roots:
            raise ConfigError("`roots` is empty — nothing would be browsable")
        if self.drop_keep_days < 0:
            raise ConfigError("`drop_keep_days` cannot be negative — 0 means keep everything")
        if self.drop_keep_days and not self.drop_dir:
            raise ConfigError(
                "`drop_keep_days` is set but `drop_dir` is empty — there is no folder to sweep"
            )
        if self.drop_dir and self.drop_dir.is_absolute() and not any(
            self.drop_dir == r or self.drop_dir.is_relative_to(r) for r in self.roots
        ):
            # Only a path written by hand can be wrong this way — a relative one is inside the
            # first root by construction. Said now rather than at the first drop: a file goes
            # there to be read again, and everything that reads goes through the jail, so a
            # `drop_dir` outside the roots is a folder things vanish into.
            raise ConfigError(
                f"`drop_dir` ({self.drop_dir}) is outside `roots` — a dropped file would land "
                "somewhere nothing here can read it back"
            )
        if self.resize_policy not in RESIZE_POLICIES:
            raise ConfigError(
                f"`resize_policy` must be one of {' | '.join(RESIZE_POLICIES)}, "
                f"not {self.resize_policy!r}"
            )
        for kind, cap in (self.viewers.get("max_bytes") or {}).items():
            if kind != "default" and kind not in VIEWER_KINDS:
                raise ConfigError(
                    f"`viewers.max_bytes` names {kind!r}, not `default` or one of "
                    f"{', '.join(VIEWER_KINDS)}"
                )
            if not isinstance(cap, int) or isinstance(cap, bool) or cap < 0:
                raise ConfigError(f"`viewers.max_bytes.{kind}` must be a non-negative number of bytes")
        for ext, kind in (self.viewers.get("force") or {}).items():
            if kind not in FORCE_KINDS:
                raise ConfigError(
                    f"`viewers.force.{ext}` names {kind!r}, not one of {', '.join(FORCE_KINDS)}"
                )
        if bool(self.tls_cert) != bool(self.tls_key):
            missing = "tls_key" if self.tls_cert else "tls_cert"
            have = "tls_cert" if self.tls_cert else "tls_key"
            raise ConfigError(f"`{have}` set without `{missing}`")

    @classmethod
    def from_dict(cls, raw: dict) -> Config:
        if not isinstance(raw, dict):
            raise ConfigError("the config file must contain a YAML mapping")
        roots = raw.get("roots") or []
        if isinstance(roots, (str, Path)):  # a single root written without a list
            roots = [roots]
        cert, key = raw.get("tls_cert"), raw.get("tls_key")
        return cls(
            token=str(raw.get("token", "")),
            roots=[Path(r) for r in roots],
            listen=str(raw.get("listen", DEFAULT_LISTEN)),
            resize_policy=str(raw.get("resize_policy", "adapt")).lower(),
            max_preview_bytes=int(raw.get("max_preview_bytes", DEFAULT_MAX_PREVIEW)),
            viewers=_viewers(raw),
            tmux_socket=raw.get("tmux_socket") or None,
            allow_write=bool(raw.get("allow_write", False)),
            include_mounts=bool(raw.get("include_mounts", False)),
            allow_proxy=bool(raw.get("allow_proxy", False)),
            address=str(raw.get("address") or "").strip(),
            ask_outside=bool(raw.get("ask_outside", True)),
            launchers=[dict(x) for x in (raw.get("launchers") or []) if isinstance(x, dict)],
            agents=[dict(x) for x in (raw.get("agents") or []) if isinstance(x, dict)],
            agents_without_asking=[str(x) for x in (raw.get("agents_without_asking") or [])],
            launches_a_minute=int(raw.get("launches_a_minute", 12)),
            relay_a_minute=int(raw.get("relay_a_minute", 30)),
            max_upload_bytes=int(raw.get("max_upload_bytes", 2 * 1024 * 1024 * 1024)),
            drop_dir=_drop_dir(raw),
            drop_keep_days=int(raw.get("drop_keep_days", 0) or 0),
            notes_dir=Path(os.path.expanduser(str(raw["notes_dir"]))) if raw.get("notes_dir") else None,
            check_releases=bool(raw.get("check_releases", True)),
            minify=bool(raw.get("minify", True)),
            ntfy=dict(raw.get("ntfy") or {}),
            report_to=dict(raw.get("report_to") or {}),
            obey_board=bool(raw.get("obey_board", False)),
            board_may_stop_argus=bool(raw.get("board_may_stop_argus", False)),
            watchers=[
                {"name": str(w.get("name") or "watcher"), "token": str(w.get("token") or ""),
                 # Off unless asked for: a watcher that could restart things without anyone
                 # saying so would make every existing board more powerful than its owner
                 # agreed to when they set it up.
                 "may_run": bool(w.get("may_run", False)),
                 # Stopping the server is the one thing a board cannot undo: nothing is
                 # listening afterwards, so it takes an SSH session to bring back. Its own
                 # flag, and it means nothing without `may_run`.
                 "may_stop_argus": bool(w.get("may_stop_argus", False))}
                for w in (raw.get("watchers") or [])
                if isinstance(w, dict) and str(w.get("token") or "").strip()
            ],
            runnable=[
                {"name": str(r.get("name") or "").strip(),
                 "run": str(r.get("run") or "").strip(),
                 "cwd": str(r.get("cwd") or "").strip()}
                for r in (raw.get("runnable") or [])
                if isinstance(r, dict) and str(r.get("name") or "").strip()
            ],
            tls_cert=Path(cert) if cert else None,
            tls_key=Path(key) if key else None,
            https_listen=str(raw.get("https_listen") or ""),
        )

    def to_dict(self) -> dict:
        return {
            "listen": self.listen,
            "token": self.token,
            "roots": [str(r) for r in self.roots],
            "resize_policy": self.resize_policy,
            "max_preview_bytes": self.max_preview_bytes,
            "viewers": self.viewers,
            "tmux_socket": self.tmux_socket,
            "check_releases": self.check_releases,
            "ntfy": self.ntfy,
            "report_to": self.report_to,
            "allow_write": self.allow_write,
            "include_mounts": self.include_mounts,
            "allow_proxy": self.allow_proxy,
            "address": self.address,
            "ask_outside": self.ask_outside,
            "launchers": self.launchers,
            "agents": self.agents,
            "agents_without_asking": self.agents_without_asking,
            "launches_a_minute": self.launches_a_minute,
            "relay_a_minute": self.relay_a_minute,
            "max_upload_bytes": self.max_upload_bytes,
            "drop_dir": str(self.drop_dir) if self.drop_dir else "",
            "drop_keep_days": self.drop_keep_days,
            "notes_dir": str(self.notes_dir) if self.notes_dir else "",
            "tls_cert": str(self.tls_cert) if self.tls_cert else None,
            "tls_key": str(self.tls_key) if self.tls_key else None,
            "https_listen": self.https_listen,
        }

    def set_in_file(self, path: Path, key: str, value: object) -> None:
        """Change one line of the config file and leave the rest exactly as it was written.

        `write_to` re-dumps the whole document, which is right when this program made the
        file and wrong the moment anybody has touched it: a YAML round trip silently drops
        every comment they wrote, and this config is meant to be read and edited by hand.
        So the line is replaced where it exists and appended where it does not, and nothing
        else in the file is even parsed.
        """
        setattr(self, key, value)
        written = yaml.safe_dump({key: value}, sort_keys=False).strip()
        if path.exists():
            lines = path.read_text(encoding="utf-8").split("\n")
            for i, line in enumerate(lines):
                if line.startswith(f"{key}:"):
                    lines[i] = written
                    break
            else:
                # Before any trailing blank lines, so the file does not grow a gap each time.
                while lines and not lines[-1].strip():
                    lines.pop()
                lines.append(written)
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        else:
            self.write_to(path)
        path.chmod(0o600)

    def write_to(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump(self.to_dict(), sort_keys=False), encoding="utf-8")
        # The file holds the access token — keep it off other users' eyes.
        path.chmod(0o600)

    @classmethod
    def load_or_create(cls, path: Path) -> tuple[Config, bool]:
        """Loads the config, creating it with a fresh random token on first run.
        Returns ``(config, was_just_created)``."""
        if path.exists():
            try:
                raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            except yaml.YAMLError as e:
                raise ConfigError(f"parsing {path}: {e}") from e
            cfg = cls.from_dict(raw)
            cfg.validate()
            return cfg, False

        cfg = cls(token=generate_token(), roots=[home()])
        cfg.write_to(path)
        return cfg, True
