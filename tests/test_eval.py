"""What ``omd ... eval`` says when the JavaScript or Obsidian itself fails."""

import json

import pytest
from fake_cdp import FakeAdb, Thrown, cdp_server
from fake_phone import FakeIOS, FakePhone

from obsidian_mobile_debug import ios
from obsidian_mobile_debug.cli import main

THROWN = "ReferenceError: missing is not defined\n    at <anonymous>:1:1"


def eval_error(platform, capsys):
    try:
        code = main([platform, "eval", "missing()", "--json"])
    except Exception as exc:  # noqa: BLE001
        pytest.fail(f"omd printed a traceback instead of an error: {exc!r}")
    assert code == 1
    return json.loads(capsys.readouterr().err)["error"]


def test_android_reports_the_error_javascript_threw(monkeypatch, tmp_path, capsys):
    adb = FakeAdb(tmp_path, monkeypatch)
    with cdp_server(lambda _expr: Thrown(THROWN)) as port:
        adb.serve(port)
        assert eval_error("android", capsys) == THROWN


def test_ios_reports_the_error_javascript_threw(monkeypatch, capsys):
    class Phone(FakePhone):
        def ev(self, expr):
            raise RuntimeError(THROWN)  # what ios.ev raises for it

    async def open_device(args):
        return FakeIOS(Phone(None, set()), bundle=args.bundle)

    monkeypatch.setattr(ios, "open_device", open_device)
    assert eval_error("ios", capsys) == THROWN


def test_an_obsidian_that_dies_meanwhile_is_reported(monkeypatch, tmp_path, capsys):
    def die(_expr):
        raise ConnectionError("Obsidian crashed")

    adb = FakeAdb(tmp_path, monkeypatch)
    with cdp_server(die) as port:
        adb.serve(port)
        error = eval_error("android", capsys)
    assert "Obsidian closed the connection" in error
    assert "adb logcat -d" in error
