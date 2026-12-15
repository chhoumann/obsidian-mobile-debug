"""Android pure helpers: adb command construction, path/vault logic, guards."""

import argparse
import asyncio
import contextlib
import json

import pytest
from fake_phone import (
    ANDROID_ROOT,
    ANDROID_SCRATCH_DIR,
    SCRATCH,
    FakePhone,
    fake_android,
    outcome,
)

from obsidian_mobile_debug import android
from obsidian_mobile_debug.cli import build_parser


def test_forward_command():
    assert android.forward_command(9333, "webview_devtools_remote_1234") == [
        "forward",
        "tcp:9333",
        "localabstract:webview_devtools_remote_1234",
    ]


def test_forward_command_custom_port():
    assert android.forward_command(9444, "webview_devtools_remote_9") == [
        "forward",
        "tcp:9444",
        "localabstract:webview_devtools_remote_9",
    ]


def test_forward_remove_command():
    assert android.forward_remove_command(9333) == ["forward", "--remove", "tcp:9333"]


def test_adb_bin_env_override(monkeypatch):
    monkeypatch.setenv("ADB", "/opt/tools/adb")
    assert android.adb_bin() == "/opt/tools/adb"


def test_adb_bin_default(monkeypatch):
    monkeypatch.delenv("ADB", raising=False)
    monkeypatch.delenv("ANDROID_SDK_ROOT", raising=False)
    monkeypatch.setattr(android.Path, "is_file", lambda _self: False)
    assert android.adb_bin() == "adb"


def test_adb_bin_uses_sdk_root(monkeypatch, tmp_path):
    adb = tmp_path / "platform-tools/adb"
    adb.parent.mkdir()
    adb.touch()
    monkeypatch.delenv("ADB", raising=False)
    monkeypatch.setenv("ANDROID_SDK_ROOT", str(tmp_path))
    assert android.adb_bin() == str(adb)


def test_normalize_android_path_ok():
    assert (
        android.normalize_android_path("/sdcard/Documents/Scratch/")
        == "/sdcard/Documents/Scratch"
    )


def test_normalize_android_path_relative_rejected():
    with pytest.raises(SystemExit):
        android.normalize_android_path("Documents/Scratch")


def test_looks_like_test_vault():
    assert android.looks_like_test_vault("MyScratchVault")
    assert android.looks_like_test_vault("debug-vault")
    assert not android.looks_like_test_vault("notes")
    assert android.looks_like_test_vault("notes", expected="notes")


def test_guard_real_vault_blocks_real(monkeypatch):
    args = argparse.Namespace(confirm_real_vault=False, test_vault=None)
    with pytest.raises(SystemExit):
        android.guard_real_vault("notes", args, "deploy")


def test_guard_real_vault_allows_flag():
    args = argparse.Namespace(confirm_real_vault=True, test_vault=None)
    android.guard_real_vault("notes", args, "deploy")  # no raise


def test_guard_real_vault_allows_test_name():
    args = argparse.Namespace(confirm_real_vault=False, test_vault=None)
    android.guard_real_vault("scratch-vault", args, "deploy")  # no raise


def _stub_adb_out(monkeypatch, *, pidof: str, unix_table: str):
    def fake_adb_out(args, *, check=True):
        if args[:2] == ["shell", "pidof"]:
            return pidof
        if args[:2] == ["shell", "cat"]:
            return unix_table
        raise AssertionError(f"unexpected adb_out call: {args}")

    monkeypatch.setattr(android, "adb_out", fake_adb_out)


def test_discover_socket_matches_pid_from_unix_table(monkeypatch):
    table = "Num ...\n0000: 00000002 @webview_devtools_remote_3632\n"
    _stub_adb_out(monkeypatch, pidof="3632", unix_table=table)
    assert android.discover_socket("md.obsidian") == (
        "webview_devtools_remote_3632",
        3632,
    )


def test_discover_socket_falls_back_when_proc_net_unix_blocked(monkeypatch):
    # Restricted /proc/net/unix: `cat` exits non-zero and adb_out(check=False)
    # returns an empty table. Discovery must still construct the socket from pidof.
    _stub_adb_out(monkeypatch, pidof="4321", unix_table="")
    assert android.discover_socket("md.obsidian") == (
        "webview_devtools_remote_4321",
        4321,
    )


def test_discover_socket_not_running_raises(monkeypatch):
    _stub_adb_out(monkeypatch, pidof="", unix_table="")
    with pytest.raises(SystemExit):
        android.discover_socket("md.obsidian")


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


def test_existing_vault_files_parses_find_output(monkeypatch):
    vault = "/sdcard/Documents/omd-scratch"
    listing = (
        f"{vault}/.obsidian/app.json\n"
        f"{vault}/.obsidian/community-plugins.json\n"
        f"{vault}/.obsidian/plugins/metaedit/data.json\n"
    )
    monkeypatch.setattr(android, "adb_out", lambda args, *, check=True: listing)
    assert android.existing_vault_files(vault) == {
        ".obsidian/app.json",
        ".obsidian/community-plugins.json",
        ".obsidian/plugins/metaedit/data.json",
    }


def test_existing_vault_files_empty_when_vault_absent(monkeypatch):
    # `find` on a missing dir prints nothing (and exits non-zero, tolerated).
    monkeypatch.setattr(android, "adb_out", lambda args, *, check=True: "")
    assert android.existing_vault_files("/sdcard/Documents/omd-scratch") == set()


class _FakeAdb:
    """Records adb invocations so provision routing can be asserted without a device."""

    def __init__(self, *, existing_listing="", exists=True):
        self.existing_listing = existing_listing
        self.exists = exists
        self.pushes: list[tuple[str, str]] = []
        self.shell_calls: list[list[str]] = []

    def adb_out(self, args, *, check=True):
        if args[:2] == ["shell", "find"]:
            return self.existing_listing
        if args[:2] == ["shell", "ls"]:
            return "present" if self.exists else ""
        if args[:2] == ["shell", "mkdir"]:
            self.shell_calls.append(args)
            return ""
        return ""

    def run_adb(self, args, *, check=True):
        if args and args[0] == "push":
            self.pushes.append((args[1], args[2]))
        else:
            self.shell_calls.append(args)


def _run_provision(monkeypatch, args, fake):
    import asyncio

    monkeypatch.setattr(android, "adb_out", fake.adb_out)
    monkeypatch.setattr(android, "run_adb", fake.run_adb)
    return asyncio.run(android.cmd_provision(args))


def test_dispatch_runs_setup_outside_asyncio(monkeypatch):
    from obsidian_mobile_debug import android_setup

    args = argparse.Namespace(cmd="setup")
    monkeypatch.setattr(android_setup, "setup_from_args", lambda received: 7)

    assert android.dispatch(args) == 7


def test_cmd_provision_first_run_writes_full_skeleton(monkeypatch, capsys):
    fake = _FakeAdb(existing_listing="")
    args = argparse.Namespace(
        vault="omd-scratch",
        vault_root="/sdcard/Documents",
        plugin=None,
        repo=None,
        main=None,
        manifest=None,
        styles=None,
        data=None,
        remove=False,
        open=False,
        confirm_real_vault=False,
        test_vault=None,
    )
    assert _run_provision(monkeypatch, args, fake) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["action"] == "provision"
    assert set(report["wrote"]) == {
        ".obsidian/app.json",
        ".obsidian/appearance.json",
        ".obsidian/core-plugins.json",
        ".obsidian/community-plugins.json",
        ".obsidian/workspace.json",
    }
    # Every skeleton file was pushed to the right absolute path.
    pushed_targets = {dest for _src, dest in fake.pushes}
    assert "/sdcard/Documents/omd-scratch/.obsidian/app.json" in pushed_targets


def test_cmd_provision_idempotent_rerun_skips_and_rewrites(monkeypatch, capsys):
    vault = "/sdcard/Documents/omd-scratch"
    listing = "\n".join(
        f"{vault}/.obsidian/{name}"
        for name in (
            "app.json",
            "appearance.json",
            "core-plugins.json",
            "community-plugins.json",
            "workspace.json",
        )
    )
    fake = _FakeAdb(existing_listing=listing)
    args = argparse.Namespace(
        vault="omd-scratch",
        vault_root="/sdcard/Documents",
        plugin=None,
        repo=None,
        main=None,
        manifest=None,
        styles=None,
        data=None,
        remove=False,
        open=False,
        confirm_real_vault=False,
        test_vault=None,
    )
    assert _run_provision(monkeypatch, args, fake) == 0
    report = json.loads(capsys.readouterr().out)
    # Only community-plugins.json (overwrite=True) is rewritten; the rest are skipped.
    assert report["wrote"] == [".obsidian/community-plugins.json"]
    assert ".obsidian/app.json" in report["skipped"]


def test_cmd_provision_remove_deletes_scratch_while_another_vault_is_open(
    monkeypatch, capsys
):
    notes = f"{ANDROID_ROOT}/notes"
    phone = FakePhone(notes, {notes, ANDROID_SCRATCH_DIR})
    fake_android(monkeypatch, phone)
    args = build_parser().parse_args(
        ["android", "provision", "--remove", "--vault", SCRATCH]
    )
    assert outcome(android.cmd_provision(args)) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["action"] == "remove" and report["removed"] is True
    assert phone.dirs == {notes}


def test_cmd_provision_remove_refuses_the_open_vault(monkeypatch):
    phone = FakePhone(ANDROID_SCRATCH_DIR, {ANDROID_SCRATCH_DIR})
    fake_android(monkeypatch, phone)
    args = build_parser().parse_args(
        ["android", "provision", "--remove", "--vault", SCRATCH]
    )
    result = outcome(android.cmd_provision(args))
    assert ANDROID_SCRATCH_DIR in phone.dirs
    assert isinstance(result, SystemExit) and "Open another vault" in str(result)


def test_cmd_provision_remove_refuses_name_match_without_recorded_path(monkeypatch):
    phone = FakePhone(None, {ANDROID_SCRATCH_DIR}, loaded=SCRATCH)
    fake_android(monkeypatch, phone)
    args = build_parser().parse_args(
        ["android", "provision", "--remove", "--vault", SCRATCH]
    )
    result = outcome(android.cmd_provision(args))
    assert ANDROID_SCRATCH_DIR in phone.dirs
    assert isinstance(result, SystemExit) and "Open another vault" in str(result)


def test_cmd_provision_remove_refuses_real_vault(monkeypatch):
    fake = _FakeAdb(exists=True)
    args = argparse.Namespace(
        vault="my-notes", vault_root="/sdcard/Documents", remove=True
    )
    with pytest.raises(SystemExit):
        _run_provision(monkeypatch, args, fake)


def test_cmd_provision_open_gets_a_fresh_install_into_the_vault(monkeypatch, capsys):
    phone = FakePhone(None, set(), all_files_access=False)
    fake_android(monkeypatch, phone)
    args = build_parser().parse_args(
        ["android", "provision", "--open", "--vault", SCRATCH]
    )
    assert outcome(android.cmd_provision(args)) == 0
    assert phone.vault_name == SCRATCH
    report = json.loads(capsys.readouterr().out)
    assert report["opened"]["allFilesAccess"] == "granted"
    assert report["opened"]["opened"] == ANDROID_SCRATCH_DIR


def test_cmd_provision_open_keeps_existing_all_files_access(monkeypatch, capsys):
    phone = FakePhone(None, set())
    fake_android(monkeypatch, phone)
    args = build_parser().parse_args(
        ["android", "provision", "--open", "--vault", SCRATCH]
    )
    assert outcome(android.cmd_provision(args)) == 0
    assert (
        json.loads(capsys.readouterr().out)["opened"]["allFilesAccess"]
        == "already-granted"
    )


def test_cmd_provision_refuses_real_vault_without_confirm(monkeypatch):
    fake = _FakeAdb(existing_listing="")
    args = argparse.Namespace(
        vault="my-notes",
        vault_root="/sdcard/Documents",
        plugin=None,
        repo=None,
        main=None,
        manifest=None,
        styles=None,
        data=None,
        remove=False,
        open=False,
        confirm_real_vault=False,
        test_vault=None,
    )
    with pytest.raises(SystemExit):
        _run_provision(monkeypatch, args, fake)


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
    monkeypatch.setattr(android, "discover_page_ws", lambda _port: ("ws://x", ""))
    monkeypatch.setattr(android, "_cdp_connect", lambda _url: _FakeSocket([error]))
    with pytest.raises(RuntimeError, match="Execution context was destroyed"):
        asyncio.run(android.ev(9333, "1"))


def test_wait_for_vault_retries_a_websocket_closed_by_the_reload(monkeypatch):
    from websockets.exceptions import ConnectionClosedError

    responses = [
        ConnectionClosedError(None, None),
        {"settled": True, "name": "omd-scratch"},
    ]

    async def ev(_port, _expr, **_kwargs):
        response = responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(android, "ev", ev)
    monkeypatch.setattr(android, "RECONNECT_POLL_SECONDS", 0)
    assert asyncio.run(android.wait_for_vault(9333, "omd-scratch")) == "omd-scratch"


@pytest.mark.parametrize("socket", ["456", "1234", "123_extra"])
def test_discovery_refuses_unrelated_socket(monkeypatch, socket):
    _stub_adb_out(
        monkeypatch, pidof="123", unix_table=f"0000: @webview_devtools_remote_{socket}"
    )
    with pytest.raises(SystemExit, match="123"):
        android.discover_socket("md.obsidian")


@pytest.mark.parametrize(
    "base", ["/other/omd-scratch", None, "/storage/emulated/0/omd-scratch"]
)
def test_deploy_requires_same_canonical_path_and_pushes_named_files(
    base, monkeypatch, tmp_path
):
    target = "/sdcard/omd-scratch"
    monkeypatch.setattr(android, "cdp_forward", lambda *_args: contextlib.nullcontext())

    async def enable(*_args):
        return {"ok": True}

    monkeypatch.setattr(android, "enable_plugin", enable)
    adb = _FakeAdb()

    async def runtime(*_args):
        return {
            "vaultName": "omd-scratch",
            "vaultBasePath": base,
            "plugin": {"instantiated": True},
        }

    def shell(args, **kwargs):
        if args[:2] == ["shell", "realpath"]:
            return args[-1].replace("/sdcard/", "/storage/emulated/0/")
        return adb.adb_out(args, **kwargs)

    monkeypatch.setattr(android, "read_runtime_state", runtime)
    monkeypatch.setattr(android, "adb_out", shell)
    monkeypatch.setattr(android, "run_adb", adb.run_adb)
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
    result = outcome(android.cmd_deploy(args))
    if base != "/storage/emulated/0/omd-scratch":
        assert not adb.pushes, "deploy wrote into a different or unverified vault"
        assert isinstance(result, SystemExit)
    else:
        directory = f"{target}/.obsidian/plugins/demo"
        assert adb.pushes == [
            (str(js), f"{directory}/main.js"),
            (str(manifest), f"{directory}/manifest.json"),
        ]
        assert result == 0


def test_adb_shell_quotes_paths_with_spaces(monkeypatch):
    adb = _FakeAdb()
    monkeypatch.setattr(android, "adb_out", adb.adb_out)
    android.push_plugin_files("/sdcard/My Vault/plugin", {})
    assert adb.shell_calls == [["shell", "mkdir", "-p", "'/sdcard/My Vault/plugin'"]]


def test_buffered_events_cannot_starve_eval_timeout(monkeypatch):
    # A websocket with queued frames can complete recv() without yielding.
    socket = _FakeSocket([{"method": "event"}] * 5 + [{"id": 1, "result": {}}])
    monkeypatch.setattr(android, "discover_page_ws", lambda _port: ("ws://x", ""))
    monkeypatch.setattr(android, "_cdp_connect", lambda _url: socket)
    with pytest.raises(TimeoutError):
        asyncio.run(android.ev(9333, "pending()", eval_timeout=0))


@pytest.mark.parametrize("enabled", [False, True])
def test_reload_rejects_uninstantiated_plugin(monkeypatch, capsys, enabled):
    async def ev(_port, expr, **kwargs):
        if expr == android.VAULT_STATE_JS:
            return {"settled": True, "name": SCRATCH}
        # Obsidian can resolve enablePluginAndSave without loading the plugin.
        return {"enabled": enabled, "instantiated": False, "version": None}

    monkeypatch.setattr(android, "cdp_forward", lambda *_args: contextlib.nullcontext())
    monkeypatch.setattr(android, "ev", ev)
    args = build_parser().parse_args(["android", "reload", "--plugin", "missing"])
    result = asyncio.run(android.cmd_reload(args))
    assert result == 2, "reload succeeded without a plugin instance"
    assert json.loads(capsys.readouterr().out)["ok"] is False


def test_logs_json_streams_only_matching_logcat_records(monkeypatch, tmp_path, capsys):
    adb = tmp_path / "adb"
    line = '12-15 22:48:57.877 I/Obsidian( 5032): "loaded"'
    adb.write_text(
        "#!/bin/sh\n"
        'if [ "$2" = "-v" ]; then\n'
        f"  echo '{line}'\n"
        "  echo 'unrelated'\n"
        "fi\n"
    )
    adb.chmod(0o755)
    monkeypatch.setenv("ADB", str(adb))
    args = build_parser().parse_args(["android", "logs", "--json"])
    assert asyncio.run(android.cmd_logs(args)) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1, "logs --json mixed a plain-text banner into the stream"
    assert json.loads(lines[0]) == {"event": "logcat", "line": line}


def test_eval_timeout_reports_one_cli_error(monkeypatch, capsys):
    socket = _FakeSocket([{"method": "event"}, {"id": 1, "result": {}}])
    monkeypatch.setattr(android, "cdp_forward", lambda *_args: contextlib.nullcontext())
    monkeypatch.setattr(android, "discover_page_ws", lambda _port: ("ws://x", ""))
    monkeypatch.setattr(android, "_cdp_connect", lambda _url: socket)
    args = build_parser().parse_args(["android", "eval", "--timeout", "0", "pending()"])
    try:
        result = asyncio.run(android.cmd_eval(args))
    except TimeoutError:
        pytest.fail("eval timeout escaped the CLI as a traceback")
    assert result == 1
    assert capsys.readouterr() == ("", "eval timed out after 0.0s: pending()\n")
