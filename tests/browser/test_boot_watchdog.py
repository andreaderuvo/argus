"""A page that never starts says so, and gets itself going again (index.html's watchdog).

A module that fails to load or link stops every module: the page stayed an empty dark window, and in
argus-bridge's window for good — an app window has no Reload, and the ⌘R plumbing.js gives it never ran
("after changes the WebKit window stays black, even if I refresh", 2026-12-15)."""

from __future__ import annotations

import os

import pytest


def test_a_page_that_started_stands_the_watchdog_down(make_page):
    page = make_page(route="#/sessions")
    page.wait("window.__argusUp === true", what="the boot marker")
    page.eval("new Promise(r => setTimeout(r, 8600))")
    assert not page.eval("!!document.getElementById('bootfail')"), "no complaint over a page that started"


def test_a_page_whose_modules_fail_reloads_once_then_says_so(make_page):
    page = make_page(route=None)
    if os.environ.get("ARGUS_ENGINE") == "webkit":
        pytest.skip("blocks a module through CDP")
    page.allow("counts.js")
    page.allow("ERR_BLOCKED")
    page.allow("console")
    page.allow("exception")
    page.send("Network.setBlockedURLs", {"urls": ["*counts.js*"]})
    page.eval("sessionStorage.removeItem('argus.bootRetry'); location.reload()")
    page.wait("!!document.getElementById('bootfail')", timeout=30, what="the complaint, after one reload by itself")
    assert page.eval("sessionStorage.getItem('argus.bootRetry')") == "2"
    assert page.eval("!window.__argusUp")
    # Its Reload works once the files load again.
    page.send("Network.setBlockedURLs", {"urls": []})
    page.eval("document.querySelector('#bootfail button').click()")
    page.wait("window.__argusUp === true", timeout=20, what="Argus up after Reload")
    assert not page.eval("!!document.getElementById('bootfail')")
