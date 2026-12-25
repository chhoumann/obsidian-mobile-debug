"""Android: adb command construction, device targeting, discovery, provision, guards."""

import argparse
import asyncio
import json

import pytest
from fake_cdp import FakeAdb
from fake_phone import (
    ANDROID_ROOT,
    ANDROID_SCRATCH_DIR,
    SCRATCH,
    FakeAndroid,
    FakePhone,
    outcome,
)

from obsidian_mobile_debug import android, android_setup, device
from obsidian_mobile_debug.cli import build_parser, main
from obsidian_mobile_debug.commands import cmd_provision
from obsidian_mobile_debug.errors import DeviceError, OmdError


def test_forward_command():
    assert android.forward_command(0, "webview_devtools_remote_1234") == [
        "forward",
        "tcp:0",
        "localabstract:webview_devtools_remote_1234",
    ]


def test_forward_remove_command():
    assert android.forward_remove_command(9333) == ["forward", "--remove", "tcp:9333"]


def test_adb_bin_env_override(monkeypatch):
    monkeypatch.setenv("ADB", "/opt/tools/adb")
    assert android.adb_bin() == "/opt/tools/adb"


def test_adb_bin_prefers_path_then_a_discovered_sdk(monkeypatch, tmp_path):
    for name in ("ADB", "ANDROID_SDK_ROOT", "ANDROID_HOME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OMD_ANDROID_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(android_setup.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(android_setup.platform, "system", lambda: "Linux")
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    assert android.adb_bin() == "adb"

    studio = tmp_path / "Android/Sdk/platform-tools/adb"
    on_path = tmp_path / "bin/adb"
    for adb in (studio, on_path):
        adb.parent.mkdir(parents=True)
        adb.write_text("")
        adb.chmod(0o755)
        assert android.adb_bin() == str(adb)


def test_adb_bin_uses_sdk_root(monkeypatch, tmp_path):
    adb = tmp_path / "platform-tools/adb"
    adb.parent.mkdir()
    adb.touch()
    monkeypatch.delenv("ADB", raising=False)
    monkeypatch.setenv("ANDROID_SDK_ROOT", str(tmp_path))
    assert android.adb_bin() == str(adb)


def test_adb_bin_uses_the_sdk_setup_installed_under_omd_state_dir(
    monkeypatch, tmp_path
):
    adb = tmp_path / "state/android-sdk/platform-tools/adb"
    adb.parent.mkdir(parents=True)
    adb.touch()
    for name in ("ADB", "ANDROID_SDK_ROOT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OMD_ANDROID_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(android_setup.platform, "system", lambda: "Linux")
    assert android.adb_bin() == str(adb), "adb_bin ignored OMD_ANDROID_STATE_DIR"


def test_normalize_android_path_ok():
    assert (
        android.normalize_android_path("/sdcard/Documents/Scratch/")
        == "/sdcard/Documents/Scratch"
    )


def test_normalize_android_path_relative_rejected():
    with pytest.raises(OmdError):
        android.normalize_android_path("Documents/Scratch")


def test_guard_real_vault_blocks_real():
    args = argparse.Namespace(confirm_real_vault=False, test_vault=None)
    with pytest.raises(OmdError):
        device.guard_real_vault("notes", args, "deploy")


def test_guard_real_vault_allows_test_name():
    args = argparse.Namespace(confirm_real_vault=False, test_vault=None)
    device.guard_real_vault("scratch-vault", args, "deploy")  # no raise


# ---------- device targeting ----------
def test_parse_adb_devices_keeps_usable_devices():
    output = (
        "List of devices attached\n"
        "emulator-5554\tdevice\n"
        "127.0.0.1:5555\toffline\n"
        "R58M\tunauthorized\n"
        "emulator-5556\tdevice product:sdk model:Pixel_6\n"
    )
    assert android.parse_adb_devices(output) == ["emulator-5554", "emulator-5556"]


def test_choose_device():
    choose = device.choose_device
    assert choose(None, ["a"], kind="Android device", hint="") == "a"
    assert choose("b", ["a", "b"], kind="Android device", hint="") == "b"
    with pytest.raises(OmdError, match="2 Android devices are attached: a, b"):
        choose(None, ["a", "b"], kind="Android device", hint="")
    with pytest.raises(DeviceError, match="No Android device found"):
        choose(None, [], kind="Android device", hint="")
    with pytest.raises(DeviceError, match="Available: a, b"):
        choose("c", ["a", "b"], kind="Android device", hint="")


# ---------- socket discovery ----------
def _phone_with_table(table, pid="123"):
    phone = FakePhone(None, set())
    phone.pid = pid
    fake = FakeAndroid(phone)
    run = fake.run_adb

    def run_adb(args, *, check=True):
        if args[:2] == ["shell", "cat"]:
            import subprocess

            return subprocess.CompletedProcess(args, 0, table, "")
        return run(args, check=check)

    fake.run_adb = run_adb
    return fake


def test_discover_socket_matches_pid_from_unix_table():
    table = "Num ...\n0000: 00000002 @webview_devtools_remote_3632\n"
    assert _phone_with_table(table, "3632").discover_socket() == (
        "webview_devtools_remote_3632",
        3632,
    )


def test_discover_socket_falls_back_when_proc_net_unix_blocked():
    # Restricted /proc/net/unix: `cat` exits non-zero and adb_out(check=False)
    # returns an empty table. Discovery must still construct the socket from pidof.
    assert _phone_with_table("", "4321").discover_socket() == (
        "webview_devtools_remote_4321",
        4321,
    )


def test_discover_socket_not_running_raises():
    with pytest.raises(DeviceError, match="not running"):
        _phone_with_table("", "").discover_socket()


@pytest.mark.parametrize("socket", ["456", "1234", "123_extra"])
def test_discovery_refuses_unrelated_socket(socket):
    fake = _phone_with_table(f"0000: @webview_devtools_remote_{socket}")
    with pytest.raises(DeviceError, match="123"):
        fake.discover_socket()


def test_connect_forwards_an_ephemeral_port_and_removes_it():
    fake = FakeAndroid(FakePhone(None, set()))

    async def run():
        async with fake.connect() as evidence:
            assert fake.port == 45678
            return evidence

    assert asyncio.run(run()) == {
        "serial": "emulator-5554",
        "pid": 4242,
        "cdpPort": 45678,
    }
    assert fake.calls[2] == [
        "forward",
        "tcp:0",
        "localabstract:webview_devtools_remote_4242",
    ]
    assert fake.calls[-1] == ["forward", "--remove", "tcp:45678"]
    assert fake.port is None


def test_connect_honors_an_explicit_port():
    fake = FakeAndroid(FakePhone(None, set()))
    fake.requested_port = 9444

    async def run():
        async with fake.connect() as evidence:
            return evidence["cdpPort"]

    assert asyncio.run(run()) == 9444
    assert fake.calls[2][1] == "tcp:9444"
    assert fake.calls[-1] == ["forward", "--remove", "tcp:9444"]


# ---------- provision ----------
def test_android_vault_dir_joins_and_normalizes():
    assert (
        android.android_vault_dir("/storage/emulated/0/Documents", "omd-scratch")
        == "/storage/emulated/0/Documents/omd-scratch"
    )
    assert (
        android.android_vault_dir("/sdcard/Documents/", "omd-scratch")
        == "/sdcard/Documents/omd-scratch"
    )


def test_existing_vault_files_lists_vault_relative_paths():
    vault = "/sdcard/Documents/omd-scratch"
    phone = FakePhone(None, set())
    for name in ("app.json", "community-plugins.json", "plugins/metaedit/data.json"):
        phone.files[f"{vault}/.obsidian/{name}"] = b""
    phone.files["/sdcard/Documents/omd-scratch-2/.obsidian/app.json"] = b""
    assert FakeAndroid(phone).existing_vault_files(vault) == {
        ".obsidian/app.json",
        ".obsidian/community-plugins.json",
        ".obsidian/plugins/metaedit/data.json",
    }


def test_existing_vault_files_empty_when_vault_absent():
    # `find` on a missing dir prints nothing (and exits non-zero, tolerated).
    fake = FakeAndroid(FakePhone(None, set()))
    assert fake.existing_vault_files("/sdcard/Documents/omd-scratch") == set()


def provision_args(*extra):
    return build_parser().parse_args(
        ["android", "provision", "--vault-root", "/sdcard/Documents", *extra]
    )


def test_dispatch_runs_setup_outside_asyncio(monkeypatch):
    args = argparse.Namespace(cmd="setup")
    monkeypatch.setattr(android_setup, "setup_from_args", lambda received: 7)

    assert android.dispatch(args) == 7


SKELETON = {
    ".obsidian/app.json",
    ".obsidian/appearance.json",
    ".obsidian/core-plugins.json",
    ".obsidian/community-plugins.json",
    ".obsidian/workspace.json",
}


def test_cmd_provision_first_run_writes_full_skeleton(capsys):
    fake = FakeAndroid(FakePhone(None, set()), vault_root="/sdcard/Documents")
    assert outcome(cmd_provision(fake, provision_args())) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["action"] == "provision"
    assert set(report["wrote"]) == SKELETON
    # Every skeleton file was pushed to the right absolute path.
    assert {dest for _src, dest in fake.pushes} == {
        f"/sdcard/Documents/omd-scratch/{relpath}" for relpath in SKELETON
    }


def test_cmd_provision_idempotent_rerun_skips_and_rewrites(capsys):
    phone = FakePhone(None, set())
    for relpath in SKELETON:
        phone.files[f"/sdcard/Documents/omd-scratch/{relpath}"] = b""
    fake = FakeAndroid(phone, vault_root="/sdcard/Documents")
    assert outcome(cmd_provision(fake, provision_args())) == 0
    report = json.loads(capsys.readouterr().out)
    # Only community-plugins.json (overwrite=True) is rewritten; the rest are skipped.
    assert report["wrote"] == [".obsidian/community-plugins.json"]
    assert ".obsidian/app.json" in report["skipped"]


def test_cmd_provision_remove_deletes_scratch_while_another_vault_is_open(capsys):
    notes = f"{ANDROID_ROOT}/notes"
    phone = FakePhone(notes, {notes, ANDROID_SCRATCH_DIR})
    args = build_parser().parse_args(
        ["android", "provision", "--remove", "--vault", SCRATCH]
    )
    assert outcome(cmd_provision(FakeAndroid(phone), args)) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["action"] == "remove" and report["removed"] is True
    assert phone.dirs == {notes}


def test_cmd_provision_remove_refuses_the_open_vault():
    phone = FakePhone(ANDROID_SCRATCH_DIR, {ANDROID_SCRATCH_DIR})
    args = build_parser().parse_args(
        ["android", "provision", "--remove", "--vault", SCRATCH]
    )
    result = outcome(cmd_provision(FakeAndroid(phone), args))
    assert ANDROID_SCRATCH_DIR in phone.dirs
    assert isinstance(result, OmdError) and "Open another vault" in str(result)


def test_cmd_provision_remove_refuses_name_match_without_recorded_path():
    phone = FakePhone(None, {ANDROID_SCRATCH_DIR}, loaded=SCRATCH)
    args = build_parser().parse_args(
        ["android", "provision", "--remove", "--vault", SCRATCH]
    )
    result = outcome(cmd_provision(FakeAndroid(phone), args))
    assert ANDROID_SCRATCH_DIR in phone.dirs
    assert isinstance(result, OmdError) and "Open another vault" in str(result)


def test_cmd_provision_remove_refuses_real_vault():
    phone = FakePhone(None, {"/sdcard/Documents/my-notes"})
    result = outcome(
        cmd_provision(
            FakeAndroid(phone), provision_args("--remove", "--vault", "my-notes")
        )
    )
    assert isinstance(result, OmdError)
    assert phone.dirs == {"/sdcard/Documents/my-notes"}


def test_cmd_provision_open_gets_a_fresh_install_into_the_vault(capsys):
    phone = FakePhone(None, set(), all_files_access=False)
    args = build_parser().parse_args(
        ["android", "provision", "--open", "--vault", SCRATCH]
    )
    assert outcome(cmd_provision(FakeAndroid(phone), args)) == 0
    assert phone.vault_name == SCRATCH
    report = json.loads(capsys.readouterr().out)
    assert report["opened"]["allFilesAccess"] == "granted"
    assert report["opened"]["opened"] == ANDROID_SCRATCH_DIR


def test_cmd_provision_open_keeps_existing_all_files_access(capsys):
    phone = FakePhone(None, set())
    args = build_parser().parse_args(
        ["android", "provision", "--open", "--vault", SCRATCH]
    )
    assert outcome(cmd_provision(FakeAndroid(phone), args)) == 0
    assert (
        json.loads(capsys.readouterr().out)["opened"]["allFilesAccess"]
        == "already-granted"
    )


def test_cmd_provision_refuses_real_vault_without_confirm():
    fake = FakeAndroid(FakePhone(None, set()), vault_root="/sdcard/Documents")
    result = outcome(cmd_provision(fake, provision_args("--vault", "my-notes")))
    assert isinstance(result, OmdError)
    assert not fake.pushes


class _FakeSocket:
    def __init__(self, responses):
        self.responses = list(responses)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def send(self, _message):
        pass

    async def recv(self):
        return json.dumps(self.responses.pop(0))


def test_ev_raises_on_a_cdp_protocol_error(monkeypatch):
    error = {
        "id": 1,
        "error": {"code": -32000, "message": "Execution context was destroyed."},
    }
    monkeypatch.setattr(android, "discover_page_ws", lambda *_args: ("ws://x", ""))
    monkeypatch.setattr(android, "_cdp_connect", lambda *_args: _FakeSocket([error]))
    with pytest.raises(RuntimeError, match="Execution context was destroyed"):
        asyncio.run(android.ev(9333, "1"))


@pytest.mark.parametrize(
    "base", ["/other/omd-scratch", None, "/storage/emulated/0/omd-scratch"]
)
def test_deploy_requires_same_canonical_path_and_pushes_named_files(base, tmp_path):
    from obsidian_mobile_debug.android import cmd_deploy

    target = "/sdcard/omd-scratch"
    phone = FakePhone(target, set())
    evaluate = phone.ev

    def runtime_with_base(expr):
        value = evaluate(expr)
        if isinstance(value, dict) and "vaultOpen" in value:
            value["vaultBasePath"] = base
        return value

    phone.ev = runtime_with_base
    fake = FakeAndroid(phone)
    js, manifest = tmp_path / "bundle.js", tmp_path / "metadata.json"
    js.write_text("// plugin")
    manifest.write_text("{}")
    args = build_parser().parse_args(
        [
            "android",
            "deploy",
            "--plugin",
            "demo",
            "--vault-path",
            target,
            "--main",
            str(js),
            "--manifest",
            str(manifest),
        ]
    )
    result = outcome(cmd_deploy(fake, args))
    if base != "/storage/emulated/0/omd-scratch":
        assert not fake.pushes, "deploy wrote into a different or unverified vault"
        assert isinstance(result, OmdError)
    else:
        directory = f"{target}/.obsidian/plugins/demo"
        assert fake.pushes == [
            (str(js), f"{directory}/main.js"),
            (str(manifest), f"{directory}/manifest.json"),
        ]
        # `demo` is not a plugin the phone can load.
        assert result == 2


def test_adb_shell_quotes_paths_with_spaces():
    fake = FakeAndroid(FakePhone(None, set()))
    fake.push_plugin_files("/sdcard/My Vault/plugin", {})
    assert fake.calls == [["shell", "mkdir", "-p", "'/sdcard/My Vault/plugin'"]]


def test_buffered_events_cannot_starve_eval_timeout(monkeypatch):
    # A websocket with queued frames can complete recv() without yielding.
    socket = _FakeSocket([{"method": "event"}] * 5 + [{"id": 1, "result": {}}])
    monkeypatch.setattr(android, "discover_page_ws", lambda *_args: ("ws://x", ""))
    monkeypatch.setattr(android, "_cdp_connect", lambda *_args: socket)
    with pytest.raises(TimeoutError):
        asyncio.run(android.ev(9333, "pending()", eval_timeout=0))


def test_logs_json_streams_only_matching_logcat_records(monkeypatch, tmp_path, capsys):
    adb = FakeAdb(tmp_path, monkeypatch)
    assert main(["android", "logs", "--json", "--seconds", "5"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1, "logs --json mixed a plain-text banner into the stream"
    assert json.loads(lines[0]) == {
        "event": "logcat",
        "line": '12-15 22:48:57.877 I/Obsidian( 5032): "loaded"',
    }
    assert "-s emulator-5554 logcat -v time" in adb.calls


def test_eval_timeout_reports_one_cli_error(monkeypatch, tmp_path, capsys):
    FakeAdb(tmp_path, monkeypatch)
    # Let the fake adb finish so the zero deadline fires inside CDP.
    monkeypatch.setattr(android, "timeout_seconds", lambda explicit=None: explicit)
    socket = _FakeSocket([{"method": "event"}, {"id": 1, "result": {}}])
    monkeypatch.setattr(android, "discover_page_ws", lambda *_args: ("ws://x", ""))
    monkeypatch.setattr(android, "_cdp_connect", lambda *_args: socket)
    try:
        result = main(["android", "eval", "--timeout", "0", "pending()"])
    except TimeoutError:
        pytest.fail("eval timeout escaped the CLI as a traceback")
    assert result == 1
    assert capsys.readouterr() == ("", "eval timed out after 0.0s: pending()\n")
