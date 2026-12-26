"""Which CDP target is Obsidian: sidebars and dead pages must never be picked."""

import asyncio
import json

import pytest
from fake_cdp import OBSIDIAN_PAGE, FakeAdb, cdp_server

from obsidian_mobile_debug import android
from obsidian_mobile_debug.cli import main
from obsidian_mobile_debug.errors import DeviceError


def target(url="http://localhost/", *, title="Obsidian", **metadata):
    return {
        "type": "page",
        "title": title,
        "url": url,
        "description": json.dumps(metadata) if metadata else "",
    }


SIDEBAR = target("about:blank", title="", attached=True, empty=False, visible=True)
UNATTACHED = target(attached=False, empty=True, never_attached=True)


def selected(*targets):
    """Index of the target omd would drive."""
    with cdp_server(lambda _expr: None, targets) as port:
        ws_url, _url = android.discover_page_ws(port)
    return int(ws_url.rsplit("/", 1)[-1])


def refusal(*targets):
    with (
        cdp_server(lambda _expr: None, targets) as port,
        pytest.raises(DeviceError) as excinfo,
    ):
        android.discover_page_ws(port)
    return str(excinfo.value)


def test_about_blank_sidebars_ahead_of_obsidian_are_not_selected():
    assert selected(SIDEBAR, SIDEBAR, OBSIDIAN_PAGE) == 2, (
        "omd selected an about:blank sidebar instead of the Obsidian page"
    )


@pytest.mark.parametrize(
    "dead",
    [
        UNATTACHED,
        target(attached=False, empty=False),
        target(attached=True, empty=True),
    ],
    ids=["unattached+empty", "unattached", "empty"],
)
def test_a_dead_localhost_page_is_not_selected_over_the_attached_one(dead):
    assert selected(dead, OBSIDIAN_PAGE) == 1, (
        "omd selected an unattached or empty page instead of the live Obsidian page"
    )


@pytest.mark.parametrize(
    "description", [None, "", "{not json", "[]", '"text"', "null", 7]
)
def test_unreadable_metadata_neither_crashes_nor_hides_the_only_obsidian_page(
    description,
):
    page = {"type": "page", "url": "http://localhost/", "description": description}
    if description is None:
        del page["description"]
    assert selected(SIDEBAR, page) == 1


def test_no_obsidian_page_lists_every_target_and_the_next_step():
    worker = {"type": "service_worker", "url": "http://localhost/sw.js"}
    message = refusal(SIDEBAR, UNATTACHED, worker)
    assert "No live Obsidian page" in message
    assert "about:blank" in message
    assert "http://localhost/" in message
    assert "attached=false" in message and "empty=true" in message
    assert "service_worker" in message
    assert "omd android pages" in message


def test_no_targets_at_all_is_an_actionable_error():
    message = refusal()
    assert "No live Obsidian page" in message
    assert "(none)" in message


def test_several_live_obsidian_pages_are_refused_rather_than_guessed():
    message = refusal(OBSIDIAN_PAGE, SIDEBAR, {**OBSIDIAN_PAGE, "title": "Second"})
    assert "2 live Obsidian pages" in message
    assert "'Obsidian'" in message and "'Second'" in message


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:3000/",
        "http://localhost.example.com/",
        "https://example.com/?u=http://localhost/",
    ],
)
def test_other_web_pages_are_not_obsidian(url):
    assert "No live Obsidian page" in refusal(target(url, attached=True, empty=False))


def test_another_app_gets_its_first_page(monkeypatch, tmp_path, capsys):
    adb = FakeAdb(tmp_path, monkeypatch)
    worker = {"type": "service_worker", "url": "https://example.com/sw.js"}
    targets = (worker, target("https://example.com/"), target("https://example.com/2"))
    with cdp_server(lambda _expr: "answered", targets) as port:
        adb.serve(port)
        other = ["--bundle", "com.example.app"]
        code = main(["android", "eval", "1", *other])
        captured = capsys.readouterr()
        assert code == 0, f"--bundle no longer reaches another app: {captured.err}"
        assert json.loads(captured.out) == "answered"
        assert main(["android", "pages", "--json", *other]) == 0
    listing = json.loads(capsys.readouterr().out)
    assert [page["selected"] for page in listing] == [False, True, False]


def test_a_busy_page_gets_the_callers_time_limit_to_list_targets():
    with cdp_server(lambda _expr: 2, listing_delay=0.5) as port:
        assert asyncio.run(android.ev(port, "1+1", eval_timeout=5)) == 2
        with pytest.raises(DeviceError, match="timed out"):
            asyncio.run(android.ev(port, "1+1", eval_timeout=0.1))


def test_pages_marks_the_selected_page(monkeypatch, tmp_path, capsys):
    adb = FakeAdb(tmp_path, monkeypatch)
    targets = (SIDEBAR, UNATTACHED, OBSIDIAN_PAGE)
    with cdp_server(lambda _expr: None, targets) as port:
        adb.serve(port)
        assert main(["android", "pages", "--json"]) == 0
        listing = json.loads(capsys.readouterr().out)
        assert main(["android", "pages"]) == 0
    assert [page["selected"] for page in listing] == [False, False, True]
    lines = capsys.readouterr().out.splitlines()
    assert [line.startswith("* ") for line in lines] == [False, False, True]
    assert "1080x2400" in lines[2]
    assert "attached=false" in lines[1]


def test_pages_still_lists_targets_when_none_can_be_selected(
    monkeypatch, tmp_path, capsys
):
    adb = FakeAdb(tmp_path, monkeypatch)
    with cdp_server(lambda _expr: None, (SIDEBAR,)) as port:
        adb.serve(port)
        assert main(["android", "pages"]) == 0
    captured = capsys.readouterr()
    assert "about:blank" in captured.out
    assert "No live Obsidian page" in captured.err
