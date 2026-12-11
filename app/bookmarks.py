"""Bookmarks: addresses worth keeping, each with a line saying what it is.

The link tray keeps what went past in a desk's terminals, and forgets it: it is a desk's
scratch list. A bookmark is the other thing — the dashboard of a run, the paper an agent
found, the page of a service started for good — kept for every desk and every device, and
asked for in words as often as by hand: "put it in the bookmarks with a short description".
So an agent may add and change one (the agent key, MCP `bookmark_add`/`bookmark_set`);
taking one away is the person's, or a request they say yes to.

Kept beside the config like the to-dos and the pinned folders, not in the preferences: the
preferences are about this screen, and a bookmark is about the work.
"""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

MAX_URL = 2000
MAX_TITLE = 200
MAX_NOTE = 1000
# A list a person still reads; past it the oldest goes.
KEEP = 1000


def clean_url(raw) -> str:
    """http(s) only: a bookmark is opened in a browser by a click, and anything else —
    javascript:, data:, file: — is either a hole in a page holding the token or a place on
    this machine, which the pinned folders already keep."""
    url = str(raw or "").strip()
    if not url:
        raise ValueError("a bookmark needs an address (https://…)")
    if "://" not in url and "." in url.split("/")[0] and " " not in url:
        url = "https://" + url
    parts = urlsplit(url)
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        raise ValueError(f"{url[:80]} is not a web address: only http:// and https:// are kept")
    if len(url) > MAX_URL:
        raise ValueError(f"an address of at most {MAX_URL} characters")
    return url


def clean_one(raw) -> dict | None:
    if not isinstance(raw, dict):
        return None
    try:
        url = clean_url(raw.get("url"))
    except ValueError:
        return None
    return {
        "id": str(raw.get("id") or uuid.uuid4().hex[:12]),
        # A number you can say, like a to-do's: "open bookmark 4". Given once, never reused.
        "n": int(raw.get("n") or 0),
        "url": url,
        "title": str(raw.get("title") or "").strip()[:MAX_TITLE],
        "note": str(raw.get("note") or "").strip()[:MAX_NOTE],
        # The session that saved or last changed it, when an agent did.
        "by": str(raw.get("by") or "")[:60],
        "at": float(raw.get("at") or time.time()),
        "moved": float(raw.get("moved") or raw.get("at") or time.time()),
    }


def load(store: Path) -> list[dict]:
    try:
        data = json.loads(store.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    items = [x for x in map(clean_one, data if isinstance(data, list) else []) if x]
    return number(items)


def number(items: list[dict]) -> list[dict]:
    top = max((x["n"] for x in items), default=0)
    for one in sorted(items, key=lambda x: x["at"]):
        if not one["n"]:
            top += 1
            one["n"] = top
    return items


def save(store: Path, items: list[dict]) -> None:
    store.parent.mkdir(parents=True, exist_ok=True)
    tmp = store.with_suffix(".json.part")
    tmp.write_text(json.dumps(items, indent=1, ensure_ascii=False), encoding="utf-8")
    tmp.chmod(0o600)
    tmp.replace(store)


def find(items: list[dict], ident) -> dict | None:
    """By id, by number ("4", "#4"), or by its address."""
    said = str(ident or "").strip()
    if not said:
        return None
    bare = said.lstrip("#")
    for one in items:
        if one["id"] == said or (bare.isdigit() and one["n"] == int(bare)) or one["url"] == said:
            return one
    return None


def add(items: list[dict], url, title="", note="", by="") -> tuple[list[dict], dict, bool]:
    """Returns the list, the bookmark and whether it was already there. The same address saved
    twice is one bookmark: its words are brought up to date (blank ones leave the old)."""
    url = clean_url(url)
    title = str(title or "").strip()[:MAX_TITLE]
    note = str(note or "").strip()[:MAX_NOTE]
    already = next((x for x in items if x["url"] == url), None)
    now = time.time()
    if already:
        if title:
            already["title"] = title
        if note:
            already["note"] = note
        if by:
            already["by"] = str(by)[:60]
        already["moved"] = now
        return items, already, True
    made = clean_one({"url": url, "title": title, "note": note, "by": by, "at": now})
    made["n"] = max((x["n"] for x in items), default=0) + 1
    items = [made, *items]
    if len(items) > KEEP:
        items = sorted(items, key=lambda x: x["at"], reverse=True)[:KEEP]
    return items, made, False


def change(items: list[dict], ident, url=None, title=None, note=None, by="") -> tuple[list[dict], dict | None]:
    one = find(items, ident)
    if not one:
        return items, None
    if url is not None:
        new = clean_url(url)
        if new != one["url"] and any(x["url"] == new for x in items):
            raise ValueError(f"{new} is already a bookmark (#{find(items, new)['n']})")
        one["url"] = new
    if title is not None:
        one["title"] = str(title).strip()[:MAX_TITLE]
    if note is not None:
        one["note"] = str(note).strip()[:MAX_NOTE]
    if by:
        one["by"] = str(by)[:60]
    one["moved"] = time.time()
    return items, one


def remove(items: list[dict], ident) -> tuple[list[dict], dict | None]:
    one = find(items, ident)
    if not one:
        return items, None
    return [x for x in items if x is not one], one


def default_store(config_path: Path) -> Path:
    return config_path.parent / "bookmarks.json"
