"""The real ``omd`` entry point against simulated devices.

Android runs the whole transport for real - adb subprocesses (a scripted
executable), the port forward, CDP target discovery and the websocket - with
only the phone simulated. iOS swaps the device factory for ``FakeIOS``, since
usbmux cannot be scripted from outside the process.
"""

import json

import pytest
from fake_cdp import FakeAdb, cdp_server
from fake_phone import SCRATCH, FakeIOS, FakePhone

from obsidian_mobile_debug import ios
from obsidian_mobile_debug.cli import main


def test_help_ignores_a_non_integer_api_variable(monkeypatch, capsys):
    monkeypatch.setenv("API", "notanint")
    with pytest.raises(SystemExit) as excinfo:
        main(["--help"])
    assert excinfo.value.code == 0
    assert "usage: omd" in capsys.readouterr().out


def test_setup_reports_a_non_integer_api_variable_as_a_usage_error(monkeypatch, capsys):
    monkeypatch.setenv("API", "notanint")
    with pytest.raises(SystemExit) as excinfo:
        main(["android", "setup"])
    assert excinfo.value.code == 2
    assert "argument --api: invalid int value: 'notanint'" in capsys.readouterr().err


def test_ios_reload_of_a_missing_plugin_exits_nonzero(monkeypatch, capsys):
    phone = FakePhone(f"documents/{SCRATCH}", set())

    async def open_device(args):
        return FakeIOS(phone, bundle=args.bundle)

    monkeypatch.setattr(ios, "open_device", open_device)
    assert main(["ios", "reload", "--plugin", "missing"]) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is False, (
        "iOS reload reported ok for a plugin that did not load"
    )
    assert report["instantiated"] is False


def test_android_reload_of_a_missing_plugin_exits_nonzero(
    monkeypatch, tmp_path, capsys
):
    adb = FakeAdb(tmp_path, monkeypatch)
    phone = FakePhone(f"/storage/emulated/0/Documents/{SCRATCH}", set())
    with cdp_server(phone.ev) as port:
        adb.serve(port)
        assert main(["android", "reload", "--plugin", "missing"]) == 2
    assert json.loads(capsys.readouterr().out)["ok"] is False


def test_android_stops_waiting_for_a_vault_that_crashed_obsidian(
    monkeypatch, tmp_path, capsys
):
    adb = FakeAdb(tmp_path, monkeypatch)
    phone = FakePhone("/storage/emulated/0/Documents/notes", set())

    def evaluate(expr):
        if phone.vault_name == SCRATCH:
            raise ConnectionError("Obsidian is gone")
        value = phone.ev(expr)
        if phone.vault_name == SCRATCH:
            adb.crash_obsidian()
        return value

    argv = ["android", "provision", "--vault", SCRATCH, "--open", "--timeout", "1"]
    with cdp_server(evaluate) as port:
        adb.serve(port)
        assert main(argv) == 1
    assert "Obsidian stopped running" in capsys.readouterr().err, (
        "omd kept waiting for an Obsidian that had crashed"
    )


def test_android_says_to_launch_obsidian_when_it_is_not_running(
    monkeypatch, tmp_path, capsys
):
    FakeAdb(tmp_path, monkeypatch).crash_obsidian()
    assert main(["android", "diagnose"]) == 1
    assert "Launch Obsidian, then retry" in capsys.readouterr().err


def test_android_forwards_an_ephemeral_port_and_removes_it(
    monkeypatch, tmp_path, capsys
):
    adb = FakeAdb(tmp_path, monkeypatch)
    with cdp_server(FakePhone(None, set()).ev) as port:
        adb.serve(port)
        assert main(["android", "pages", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["type"] == "page"
    forward = (
        "-s emulator-5554 forward tcp:0 localabstract:webview_devtools_remote_4242"
    )
    assert forward in adb.calls, "the CDP forward did not ask adb for an ephemeral port"
    assert adb.calls[-1] == f"-s emulator-5554 forward --remove tcp:{port}"


def test_several_android_devices_need_an_explicit_target(monkeypatch, tmp_path, capsys):
    adb = FakeAdb(tmp_path, monkeypatch, devices=("emulator-5554", "emulator-5556"))
    assert main(["android", "diagnose"]) == 1
    error = capsys.readouterr().err
    assert "2 Android devices are attached: emulator-5554, emulator-5556" in error
    assert "--device" in error
    assert adb.calls == ["devices"], "omd talked to a device it had to guess"


@pytest.mark.parametrize(
    ("flag", "env"),
    [
        (["--device", "emulator-5556"], {}),
        ([], {"OMD_DEVICE": "emulator-5556"}),
        ([], {"ANDROID_SERIAL": "emulator-5556"}),
    ],
)
def test_android_commands_target_the_requested_device(
    monkeypatch, tmp_path, capsys, flag, env
):
    adb = FakeAdb(tmp_path, monkeypatch, devices=("emulator-5554", "emulator-5556"))
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    with cdp_server(FakePhone(None, set()).ev) as port:
        adb.serve(port)
        assert main(["android", "pages", *flag]) == 0
    device_calls = adb.calls[1:]
    assert device_calls and all(
        call.startswith("-s emulator-5556 ") for call in device_calls
    ), device_calls


def test_an_unattached_device_is_named_with_the_alternatives(
    monkeypatch, tmp_path, capsys
):
    FakeAdb(tmp_path, monkeypatch)
    assert main(["android", "pages", "--device", "emulator-9999"]) == 1
    error = capsys.readouterr().err
    assert "'emulator-9999' is not available. Available: emulator-5554" in error


def test_json_errors_are_machine_readable(monkeypatch, tmp_path, capsys):
    FakeAdb(tmp_path, monkeypatch, devices=())
    assert main(["android", "pages", "--json"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    error = json.loads(captured.err)
    assert error["ok"] is False
    assert error["error"].startswith("No Android device found.")
