"""The Links window's filter: plain text, or a regular expression with `.*` (kept per desk) or
between slashes; a broken expression is said and the list is left whole."""

from __future__ import annotations

from .test_flows import eventually



def test_the_links_filter_takes_a_regular_expression(make_page, argus):
    links = [{"text": t, "at": 9e12, "count": 1, **({"url": True} if t.startswith("http") else {})}
             for t in ("/data/run1/report.pdf", "/data/run2/a.b.txt", "https://localhost:5002/x", "README.md")]
    argus.api("/api/prefs", "PATCH", {"changes": {"ws": 1, "wsSeq": 1, "links": {"1": links}, "workspaces": [
        {"id": 1, "name": "Main", "desktop": [{"kind": "links"}]}]}})
    page = make_page(route="#/wall?ws=1")
    page.wait("!!document.querySelector('.traysearch')", timeout=15)
    count = "document.querySelector('.trayfind .meta').textContent"
    box = "document.querySelector('.traysearch')"
    typed = lambda s: page.eval(f"(() => {{ const b = {box}; b.value = {s!r}; b.dispatchEvent(new Event('input')); }})()")
    typed("a.b")
    page.wait(f"{count} === '1 of 4'", timeout=5, what="plain: the dot a dot")
    typed(r"/\.(pdf|md)$/")
    page.wait(f"{count} === '2 of 4'", timeout=5, what="between slashes: a regex, switch off")
    page.click_at(*page._center("document.querySelector('.trayrx')"))
    typed("run[12]/")
    page.wait(f"{count} === '2 of 4'", timeout=5, what="with the switch: a regex")
    typed("*.pdf")
    page.wait(f"{count} === '1 of 4' && !{box}.classList.contains('bad')", timeout=5,
              what="a file pattern with the switch on: read as one, not refused")
    typed("(unclosed")
    page.wait(f"{count} === 'not a regular expression' && {box}.classList.contains('bad')", timeout=5, what="said")
    eventually(lambda: argus.api("/api/prefs")["prefs"].get("trayRegex", {}).get("1") is True, timeout=10, what="kept for the desk")


def test_a_link_shows_its_file_name_first(make_page, argus):
    links = [{"text": "https://example.org/a/very/long/path/that/goes/on/and/on/My%20Report.pdf", "at": 9e12, "count": 1, "url": True},
             {"text": "/mnt/data/projects/salmonella/cgmlst/runs/2026-10-11/results/distance_matrix.tsv", "at": 9e12, "count": 1}]
    argus.api("/api/prefs", "PATCH", {"changes": {"ws": 1, "wsSeq": 1, "links": {"1": links}, "workspaces": [
        {"id": 1, "name": "Main", "desktop": [{"kind": "links"}]}]}})
    page = make_page(route="#/wall?ws=1")
    page.wait("document.querySelectorAll('.linkname').length === 2", timeout=15)
    names = page.eval("[...document.querySelectorAll('.linkname')].map(n => n.textContent)")
    assert names == ["My Report.pdf", "distance_matrix.tsv"], names
    # The name is never the part cut: it fits whole even with the window narrow.
    page.eval("document.querySelector('.win[data-kind=\"links\"]').style.width = '300px'")
    assert page.eval("[...document.querySelectorAll('.linkname')].every(n => n.scrollWidth <= n.clientWidth + 1)")
    assert page.eval("document.querySelector('.linkwhere').textContent").startswith("example.org/a/very")


def test_a_link_can_be_starred_into_the_sidebar(make_page, argus):
    target = argus.root / "notes.txt"
    links = [{"text": str(target), "at": 9e12, "count": 1}, {"text": "https://example.org/x.pdf", "at": 9e12, "count": 1, "url": True}]
    argus.api("/api/prefs", "PATCH", {"changes": {"ws": 1, "wsSeq": 1, "links": {"1": links}, "workspaces": [
        {"id": 1, "name": "Main", "desktop": [{"kind": "links"}]}]}})
    try:
        page = make_page(route="#/wall?ws=1")
        page.wait("document.querySelectorAll('.trayline').length === 2", timeout=15)
        assert page.eval("document.querySelectorAll('.traystar:not(.traymark)').length") == 1, "a path is starred into the favourites"
        page.click_at(*page._center("document.querySelector('.win[data-kind=links] .traystar:not(.traymark)')"))
        eventually(lambda: str(target) in [f["path"] for f in argus.api("/api/favourites")["main"]],
                   timeout=10, what="kept among the favourites")
        page.wait("document.querySelector('.traystar:not(.traymark)').classList.contains('on')", timeout=5, what="the star lit")
        page.wait("[...document.querySelectorAll('#railfavs .railfav .railname')].some(n => n.textContent === 'notes.txt')"
                  " && document.querySelector('#railfavs .railhead .railname').textContent === 'Starred'", timeout=5,
                  what="in the sidebar, under Starred")
        page.click_at(*page._center("document.querySelector('.win[data-kind=links] .traystar:not(.traymark)')"))
        eventually(lambda: str(target) not in [f["path"] for f in argus.api("/api/favourites")["main"]],
                   timeout=10, what="and unstarred")
        # A URL's star keeps it in the bookmarks instead, for every desk.
        page.click_at(*page._center("document.querySelector('.win[data-kind=links] .traymark')"))
        eventually(lambda: [b["url"] for b in argus.api("/api/bookmarks")["items"]] == ["https://example.org/x.pdf"],
                   timeout=10, what="kept in the bookmarks")
        page.wait("document.querySelector('.traymark').classList.contains('on')", timeout=5, what="its star lit")
    finally:
        for b in argus.api("/api/bookmarks")["items"]:
            argus.api(f"/api/bookmarks/{b['id']}", "DELETE")
        for g, items in argus.api("/api/favourites").items():
            for f in items:
                argus.api("/api/favourites", "POST", {"path": f["path"], "group": g})


def test_a_file_window_has_the_same_star(make_page, argus):
    target = argus.root / "notes.txt"
    links = [{"text": str(target), "at": 9e12, "count": 1}]
    argus.api("/api/prefs", "PATCH", {"changes": {"ws": 1, "wsSeq": 1, "links": {"1": links}, "workspaces": [
        {"id": 1, "name": "Main", "desktop": [{"kind": "file", "path": str(target)}, {"kind": "links"}]}]}})
    star = "document.querySelector('.win[data-kind=\"file\"] .filestar')"
    try:
        page = make_page(route="#/wall?ws=1")
        page.wait(f"!!{star}", timeout=15, what="the star on the file's window")
        page.window_action('.win[data-kind="file"]', "Star it")
        eventually(lambda: str(target) in [f["path"] for f in argus.api("/api/favourites")["main"]],
                   timeout=10, what="kept among the favourites")
        page.wait(f"{star}.classList.contains('on')", timeout=5, what="the star lit")
        page.wait("[...document.querySelectorAll('#railfavs .railfav .railname')].some(n => n.textContent === 'notes.txt')",
                  timeout=5, what="in the sidebar")
        # Unstarred from Links, the window's star goes out too.
        page.click_at(*page._center("document.querySelector('.win[data-kind=links] .traystar')"))
        page.wait(f"!{star}.classList.contains('on')", timeout=10, what="the window's star out")
        assert str(target) not in [f["path"] for f in argus.api("/api/favourites").get("main", [])]
    finally:
        for g, items in argus.api("/api/favourites").items():
            for f in items:
                argus.api("/api/favourites", "POST", {"path": f["path"], "group": g})
