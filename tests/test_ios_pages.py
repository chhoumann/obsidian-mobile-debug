"""Which inspector page is Obsidian: its sidebars list the same URL and never run the app."""

import asyncio
import itertools
import json
from types import SimpleNamespace

import pytest
from fake_phone import SCRATCH, FakeIOS, FakePhone

from obsidian_mobile_debug import device, ios, timeouts
from obsidian_mobile_debug.cli import main

APP_URL = "capacitor://localhost"


class InspectedPage:
    """A listed page. Only the one running Obsidian answers for ``phone``."""

    def __init__(
        self,
        id_,
        *,
        phone=None,
        opened=False,
        url=APP_URL,
        protocol="capacitor:",
        bundle="md.obsidian",
        closing=False,
        error=None,
    ):
        self.application = SimpleNamespace(id_="PID:1", bundle=bundle, name="App")
        self.page = SimpleNamespace(id_=id_)
        self.phone = phone
        self.facts = {"opened": opened, "protocol": protocol}
        self.url = url
        self.closing = closing
        self.error = error

    def __str__(self):
        return f"<App(1) URL:{self.url}>"

    def ev(self, expr):
        if self.phone:
            return self.phone.ev(expr)
        # What Obsidian's vault-state check reads in a sidebar: it never settles.
        return {"settled": False, "name": None, "path": None, "page": self.page.id_}


class Session:
    def __init__(self, page):
        self.page = page
        self.result = None
        self.response_methods = {}
        self._receive_task = asyncio.create_task(asyncio.Event().wait())

    async def runtime_enable(self):
        pass

    async def console_enable(self):
        self.response_methods["Console.messageAdded"](
            {
                "params": {
                    "message": {
                        "level": "log",
                        "text": f"console of page {self.page.page.id_}",
                    }
                }
            }
        )

    async def runtime_evaluate(self, expression, return_by_value):
        if self.page.closing:
            await asyncio.Event().wait()
        if self.page.error:
            raise self.page.error
        if "window.opener" in expression:
            return json.dumps(self.page.facts)
        if "__source=" in expression:
            source = expression.split("__source=", 1)[1]
            expr, _end = json.JSONDecoder().raw_decode(source)
            self.result = {"ok": json.dumps(self.page.ev(expr))}
            return 0
        return json.dumps(self.result)


class Inspector:
    def __init__(self, pages):
        self.listed = list(pages)
        self.sessions = []

    async def connect(self):
        pass

    async def close(self):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        pass

    async def pages(self, bundle):
        return list(self.listed)

    def is_listed(self, target):
        return target in self.listed

    async def inspector_session(self, application, page):
        target = next(entry for entry in self.listed if entry.page is page)
        session = Session(target)
        self.sessions.append(session)
        if target.closing:
            asyncio.get_running_loop().call_later(0.05, self.listed.remove, target)
        return session


class InspectedIOS(FakeIOS):
    """FakeIOS with the real page selection on top of a fake inspector."""

    page = ios.IOSDevice.page


@pytest.fixture
def inspect(monkeypatch):
    def install(*pages, phone=None):
        inspectors = []

        def inspector(lockdown):
            inspectors.append(Inspector(pages))
            return inspectors[-1]

        async def open_device(args):
            return InspectedIOS(phone or FakePhone(None, set()), args.bundle)

        monkeypatch.setattr(ios, "_inspector", inspector)
        monkeypatch.setattr(ios, "open_device", open_device)
        return inspectors

    return install


def obsidian(id_=1, phone=None, **kwargs):
    return InspectedPage(
        id_, phone=phone or FakePhone("documents/notes", {"/Documents/notes"}), **kwargs
    )


def sidebar(id_, **kwargs):
    return InspectedPage(id_, opened=True, **kwargs)


ORDERS = list(itertools.permutations([1, 2, 3]))


def pages_in(order, phone=None):
    pages = {1: obsidian(phone=phone), 2: sidebar(2), 3: sidebar(3)}
    return [pages[id_] for id_ in order]


@pytest.mark.parametrize("order", ORDERS)
def test_every_command_reaches_the_page_that_runs_obsidian(
    order, inspect, capsys, tmp_path
):
    phone = FakePhone("documents/notes", {"/Documents/notes"})
    inspect(*pages_in(order, phone), phone=phone)

    assert main(["ios", "eval", "1", "--timeout", "1"]) == 0
    evaluated = json.loads(capsys.readouterr().out)
    assert evaluated == {"ok": True}, "eval ran in a sidebar instead of Obsidian"

    assert main(["ios", "diagnose", "--timeout", "1"]) == 0
    assert json.loads(capsys.readouterr().out)["runtime"]["vaultName"] == "notes"

    assert main(["ios", "logs", "--seconds", "0", "--timeout", "1", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["text"] == "console of page 1"

    assert main(["ios", "pages", "--timeout", "1"]) == 0
    listing = capsys.readouterr().out.splitlines()
    assert [line.split(":")[0] for line in listing[:3]] == [str(id_) for id_ in order]
    assert listing[3] == "omd uses page 1"

    (tmp_path / "main.js").write_text("// plugin")
    (tmp_path / "manifest.json").write_text("{}")
    verify = ["ios", "verify", "--plugin", "quickadd", "--repo", str(tmp_path)]
    assert main([*verify, "--cleanup", "--timeout", "1"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["runtime"]["vaultName"] == SCRATCH
    # Released in v0.3.0.
    assert report["diagnose"].get("inspectorTarget") == f"<App(1) URL:{APP_URL}>"
    assert report["restore"]["ok"] and report["cleanup"]["ok"]


def test_a_sidebar_that_closes_while_attaching_is_not_waited_for(inspect, capsys):
    inspect(sidebar(2, closing=True), obsidian())
    assert main(["ios", "eval", "1", "--timeout", "2"]) == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True}


def test_a_page_still_loading_is_selected_and_waited_for(inspect, capsys):
    phone = FakePhone("documents/notes", {"/Documents/notes"}, starting=True)
    inspect(sidebar(2), obsidian(phone=phone))
    assert main(["ios", "diagnose", "--timeout", "5"]) == 0
    assert json.loads(capsys.readouterr().out)["runtime"]["vaultName"] == "notes"


def test_no_obsidian_page_lists_every_page_and_why_it_was_refused(inspect, capsys):
    inspect(
        sidebar(2),
        InspectedPage(3, url="https://example.com/", protocol="https:"),
        sidebar(4, url="about:blank#sidebar-left", closing=True),
        InspectedPage(5, error=KeyError("preview")),
    )
    assert main(["ios", "eval", "1", "--timeout", "2"]) == 1
    message = capsys.readouterr().err
    assert "Found 0 pages running Obsidian" in message
    assert "URL:capacitor://localhost> | opened by another page" in message
    assert "URL:https://example.com/> | not an app page" in message
    assert "URL:about:blank#sidebar-left> | closed" in message
    assert "could not be read: KeyError('preview')" in message
    assert "omd ios pages" in message


@pytest.mark.parametrize(
    "command",
    [
        ["diagnose"],
        ["reload", "--plugin", "quickadd"],
        ["provision", "--vault", SCRATCH, "--open"],
    ],
    ids=lambda command: command[0],
)
def test_a_closed_obsidian_is_reported_rather_than_waited_for(command, inspect, capsys):
    inspect()
    assert main(["ios", *command, "--timeout", "1"]) == 1
    message = capsys.readouterr().err
    assert message.startswith("No inspectable page for bundle 'md.obsidian'."), (
        "omd kept waiting for an Obsidian that is not open"
    )
    assert "open the app" in message


@pytest.mark.parametrize("command", [["diagnose"], ["eval", "1"], ["pages"]])
def test_a_suspended_obsidian_is_waited_for_out_loud(
    command, inspect, capsys, monkeypatch
):
    async def pages(self, bundle):
        await asyncio.Event().wait()

    inspect()
    monkeypatch.setattr(Inspector, "pages", pages)
    monkeypatch.setattr(timeouts, "NOTICE_SECONDS", 0.05, raising=False)
    assert main(["ios", *command, "--timeout", "0.5"]) == 1
    notice = capsys.readouterr().err.splitlines()[0]
    assert notice.startswith("Still waiting for "), "omd waited without a word"
    assert "nlock the phone and open the app" in notice


@pytest.mark.parametrize("command", [["diagnose"], ["eval", "1"]])
def test_a_slow_connection_is_explained_rather_than_blamed(
    command, inspect, capsys, monkeypatch
):
    async def connect(self):
        await asyncio.sleep(0.3)

    inspect(obsidian())
    monkeypatch.setattr(Inspector, "connect", connect)
    monkeypatch.setattr(timeouts, "NOTICE_SECONDS", 0.05)
    assert main(["ios", *command]) == 0
    # The eval after it may get a line of its own: a slow machine takes that long.
    notice = capsys.readouterr().err.splitlines()[0]
    assert "can take about 10 seconds to accept a new connection" in notice, (
        "omd made an ordinary connection sound like a problem"
    )
    assert "force-quit" not in notice and "trust" not in notice


def test_an_obsidian_that_is_reloading_is_waited_for(inspect, capsys, monkeypatch):
    monkeypatch.setattr(device, "RECONNECT_POLL_SECONDS", 0)
    phone = FakePhone("documents/notes", {"/Documents/notes"})
    inspectors = inspect(obsidian(phone=phone), phone=phone)
    listing = Inspector.pages

    async def pages(self, bundle):
        # The first look after the vault switch lands before the page is back.
        return [] if len(inspectors) == 2 else await listing(self, bundle)

    monkeypatch.setattr(Inspector, "pages", pages)
    argv = ["ios", "provision", "--vault", SCRATCH, "--open", "--timeout", "1"]
    assert main(argv) == 0
    assert json.loads(capsys.readouterr().out)["opened"]
    assert len(inspectors) == 3


def test_two_obsidian_pages_are_refused_rather_than_guessed(inspect, capsys):
    inspect(obsidian(1), obsidian(2))
    assert main(["ios", "eval", "1", "--timeout", "1"]) == 1
    assert "Found 2 pages running Obsidian" in capsys.readouterr().err


def test_pages_lists_pages_even_when_none_runs_obsidian(inspect, capsys):
    inspect(sidebar(2))
    assert main(["ios", "pages", "--timeout", "1"]) == 0
    captured = capsys.readouterr()
    assert captured.out.splitlines() == ["2: <App(1) URL:capacitor://localhost>"]
    assert "Found 0 pages running Obsidian" in captured.err


def test_another_bundle_is_not_held_to_obsidians_page_rule(inspect, capsys):
    other = {"bundle": "com.example.app", "protocol": "https:"}
    inspect(sidebar(2), obsidian(1), obsidian(7, **other))
    argv = ["ios", "eval", "1", "--bundle", "com.example.app", "--timeout", "1"]
    assert main(argv) == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True}


def test_no_session_keeps_polling_after_the_command(inspect):
    inspectors = inspect(sidebar(2), sidebar(3, closing=True), obsidian())

    async def run():
        async with ios.inspector_session(None, "md.obsidian") as (target, _session):
            assert target.page.id_ == 1
        sessions = inspectors[0].sessions
        assert len(sessions) == 3
        for session in sessions:
            assert session._receive_task.done(), (
                f"the session on page {session.page.page.id_} still polls"
            )

    asyncio.run(run())
