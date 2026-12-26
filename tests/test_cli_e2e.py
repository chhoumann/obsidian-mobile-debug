"""The real ``omd`` entry point against simulated devices.

Android runs the whole transport for real - adb subprocesses (a scripted
executable), the port forward, CDP target discovery and the websocket - with
only the phone simulated. iOS swaps the device factory for ``FakeIOS``, since
usbmux cannot be scripted from outside the process.
"""

import json
import threading
import time

import pytest
from fake_cdp import FakeAdb, cdp_server
from fake_phone import SCRATCH, FakeIOS, FakePhone

from obsidian_mobile_debug import android, device, ios, timeouts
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


OPEN_SCRATCH = ["android", "provision", "--vault", SCRATCH, "--open", "--timeout", "3"]


def test_android_restores_the_forward_a_reconnect_drops(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(device, "RECONNECT_POLL_SECONDS", 0)
    adb = FakeAdb(tmp_path, monkeypatch)
    phone = FakePhone("/storage/emulated/0/Documents/notes", set())
    dropped_after = None

    def evaluate(expr):
        nonlocal dropped_after
        forward = f"-s emulator-5554 forward tcp:{port} localabstract:"
        if dropped_after is not None and not any(
            call.startswith(forward) for call in adb.calls[dropped_after:]
        ):
            raise ConnectionError("nothing forwards this port")
        value = phone.ev(expr)
        if "location.reload" in expr:
            dropped_after = len(adb.calls)
        return value

    with cdp_server(evaluate) as port:
        adb.serve(port)
        code = main(OPEN_SCRATCH)
    assert code == 0, f"omd kept using a dead port: {capsys.readouterr().err}"


@pytest.mark.parametrize("comes_back", [True, False], ids=["phone", "dead emulator"])
def test_a_device_adb_loses_is_waited_for_only_while_it_can_return(
    comes_back, monkeypatch, tmp_path, capsys
):
    monkeypatch.setattr(device, "RECONNECT_POLL_SECONDS", 0)
    monkeypatch.setattr(android, "is_listening", lambda port: comes_back, raising=False)
    adb = FakeAdb(tmp_path, monkeypatch)
    phone = FakePhone("/storage/emulated/0/Documents/notes", set())

    def evaluate(expr):
        if "location.reload" in expr:
            adb.fail_pidof("adb: device 'emulator-5554' not found")
        return phone.ev(expr)

    with cdp_server(evaluate) as port:
        adb.serve(port)
        code = main(OPEN_SCRATCH)
    assert code == (0 if comes_back else 1), capsys.readouterr().err


@pytest.mark.parametrize("call", [1, 2, 3])
def test_a_check_adb_cuts_short_does_not_mean_obsidian_stopped(
    call, monkeypatch, tmp_path, capsys
):
    monkeypatch.setattr(device, "RECONNECT_POLL_SECONDS", 0)
    monkeypatch.setattr(android, "is_listening", lambda port: True)
    adb = FakeAdb(tmp_path, monkeypatch)
    adb.fail_pidof(code=255, call=call)
    phone = FakePhone("/storage/emulated/0/Documents/notes", set())
    with cdp_server(phone.ev) as port:
        adb.serve(port)
        code = main(OPEN_SCRATCH)
    error = capsys.readouterr().err
    assert "stopped running" not in error and "is not running" not in error
    # Nothing is connected yet at the first check, so that one ends the command.
    assert code == (1 if call == 1 else 0), error
    if call == 1:
        assert "Could not check on emulator-5554" in error


def test_a_device_without_pidof_is_not_called_disconnected(
    monkeypatch, tmp_path, capsys
):
    FakeAdb(tmp_path, monkeypatch).fail_pidof(
        "/system/bin/sh: pidof: not found", code=127
    )
    assert main(["android", "diagnose"]) == 1
    error = capsys.readouterr().err
    assert "pidof: not found" in error
    assert "lost" not in error


@pytest.mark.parametrize("throwaway", [False, True], ids=["phone", "throwaway"])
def test_a_crash_names_a_log_that_is_still_there(
    throwaway, monkeypatch, tmp_path, capsys
):
    adb = FakeAdb(tmp_path, monkeypatch)
    if throwaway:
        monkeypatch.setenv(android.THROWAWAY_ENV, "emulator-5554")

    def evaluate(expr):
        adb.crash_obsidian()
        return {"settled": False}

    with cdp_server(evaluate) as port:
        adb.serve(port)
        assert main(["android", "diagnose", "--timeout", "3"]) == 1
    error = capsys.readouterr().err
    assert "Obsidian stopped running" in error
    if throwaway:
        assert "adb -s" not in error, "omd erases this emulator before you can ask it"
    else:
        # The crash buffer names the crash; only the main log has V8's reason for it.
        assert error.rstrip().endswith("adb -s emulator-5554 logcat -d")


@pytest.mark.parametrize("as_json", [False, True], ids=["text", "json"])
def test_javascript_that_takes_long_is_waited_for_out_loud(
    as_json, monkeypatch, tmp_path, capsys
):
    monkeypatch.setattr(timeouts, "NOTICE_SECONDS", 0.05, raising=False)
    adb = FakeAdb(tmp_path, monkeypatch)

    def evaluate(expr):
        time.sleep(0.4)
        return 1

    with cdp_server(evaluate) as port:
        adb.serve(port)
        assert main(["android", "eval", "1", *(["--json"] if as_json else [])]) == 0
    captured = capsys.readouterr()
    assert captured.out == "1\n"
    notices = [line for line in captured.err.splitlines() if "JavaScript" in line]
    assert len(notices) == 1, "omd waited without a word"
    notice = json.loads(notices[0])["waiting"] if as_json else notices[0]
    # It may well be healthy, so omd must not send anyone off to restart Obsidian.
    assert notice == (
        "Still waiting for the JavaScript to finish. Press Ctrl+C to stop."
    )


def test_a_wait_leaves_no_thread_behind():
    before = threading.active_count()
    for _ in range(200):
        with timeouts.waiting("nothing"):
            pass
        assert threading.active_count() == before


def test_ordinary_commands_stay_quiet(monkeypatch, tmp_path, capsys):
    adb = FakeAdb(tmp_path, monkeypatch)
    phone = FakePhone("/storage/emulated/0/Documents/notes", set())
    with cdp_server(phone.ev) as port:
        adb.serve(port)
        assert main(["android", "diagnose"]) == 0
    assert capsys.readouterr().err == ""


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
