"""Pure pieces of the verify loop: probe resolution, pass rules, CLI, events."""

import argparse
import asyncio
import contextlib
import json

import pytest

from obsidian_mobile_debug import android, verify
from obsidian_mobile_debug.android import format_cdp_console_event
from obsidian_mobile_debug.cli import build_parser
from obsidian_mobile_debug.errors import OmdError


def parse(*argv):
    return build_parser().parse_args(argv)


def test_probe_passed_rules():
    assert verify.probe_passed({"ok": True})
    assert verify.probe_passed({"anything": 1})
    assert verify.probe_passed("string result")
    assert verify.probe_passed(None)
    assert not verify.probe_passed({"ok": False})
    assert not verify.probe_passed({"ok": False, "reason": "x"})


def test_resolve_probes_defaults_to_core_smoke():
    args = argparse.Namespace(probe=None)
    resolved = verify.resolve_probes(args)
    assert [ref for ref, _source in resolved] == ["core_smoke"]
    assert all(source.strip() for _ref, source in resolved)


def test_resolve_probes_keeps_order_and_paths(tmp_path):
    probe = tmp_path / "custom.js"
    probe.write_text("({ok: true})", encoding="utf-8")
    args = argparse.Namespace(probe=["core_smoke", str(probe)])
    resolved = verify.resolve_probes(args)
    assert [ref for ref, _source in resolved] == ["core_smoke", str(probe)]
    assert resolved[1][1] == "({ok: true})"


def test_resolve_probes_unknown_probe_is_tool_error():
    with pytest.raises(OmdError):
        verify.resolve_probes(argparse.Namespace(probe=["does_not_exist"]))


def test_summarize_assertions():
    summary = {}
    verify.summarize_assertions(summary, [])
    assert summary["assertions"] == {"passed": True, "failures": []}
    verify.summarize_assertions(summary, ["probe 'x' failed"])
    assert summary["assertions"]["passed"] is False


def test_cli_ios_verify_args():
    args = parse(
        "ios",
        "verify",
        "--plugin",
        "quickadd",
        "--repo",
        "/tmp/qa",
        "--probe",
        "core_smoke",
        "--probe",
        "./p.js",
        "--logs-seconds",
        "10",
    )
    assert args.cmd == "verify"
    assert args.plugin == "quickadd"
    assert args.probe == ["core_smoke", "./p.js"]
    assert args.logs_seconds == 10
    assert args.vault is None
    assert args.keep_vault is False
    assert args.cleanup is False


def test_cli_android_verify_has_port_and_root():
    args = parse("android", "verify", "--plugin", "quickadd", "--repo", "/tmp/qa")
    assert args.port is None
    assert args.vault_root == "/storage/emulated/0/Documents"


def test_cli_verify_requires_plugin():
    with pytest.raises(SystemExit):
        parse("ios", "verify")


def test_format_cdp_console_event_maps_types_and_args():
    params = {
        "type": "warning",
        "timestamp": 1783954632855.5,
        "args": [
            {"type": "string", "value": "[tag]"},
            {"type": "object", "subtype": "null", "value": None},
            {"type": "undefined"},
        ],
    }
    event = format_cdp_console_event(params, "2026-07-13T12:00:00.000+00:00")
    assert event["level"] == "warning"
    assert event["args"] == ["[tag]", None, {"type": "undefined"}]
    assert event["text"] == "[tag] null undefined"
    assert event["deviceTimestamp"] == 1783954632855.5


def test_format_cdp_console_event_unknown_type_falls_back_to_log():
    event = format_cdp_console_event({"type": "table", "args": []}, "t")
    assert event["level"] == "log"


@contextlib.contextmanager
def _cdp_page(frames):
    """A real local server standing in for a CDP page: /json listing plus its websocket."""
    import threading
    from http import HTTPStatus

    from websockets.sync.server import serve

    def process_request(connection, request):
        if request.path == "/json":
            url = f"ws://127.0.0.1:{connection.local_address[1]}/devtools/page/1"
            return connection.respond(
                HTTPStatus.OK,
                json.dumps(
                    [
                        {
                            "type": "page",
                            "url": "http://localhost/",
                            "webSocketDebuggerUrl": url,
                        }
                    ]
                ),
            )

    def handler(ws):
        from websockets.exceptions import ConnectionClosedOK

        with contextlib.suppress(ConnectionClosedOK):
            for frame in frames:
                ws.send(json.dumps(frame))
        for _message in ws:  # hold the socket open until the client closes it
            pass

    with serve(handler, "127.0.0.1", 0, process_request=process_request) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield server.socket.getsockname()[1]
        server.shutdown()


def test_ev_with_console_preserves_events_on_probe_exception():
    """A probe that throws must not discard console output captured before it."""
    from obsidian_mobile_debug import android

    frames = [
        {"id": 1, "result": {}},
        {
            "method": "Runtime.consoleAPICalled",
            "params": {"type": "error", "args": [{"type": "string", "value": "diag"}]},
        },
        {
            "id": 2,
            "result": {
                "exceptionDetails": {
                    "exception": {"description": "Error: probe blew up"}
                }
            },
        },
    ]
    events = []

    async def run():
        with _cdp_page(frames) as port:
            await android.ev_with_console(port, "boom()", eval_timeout=5, events=events)

    with pytest.raises(RuntimeError, match="probe blew up"):
        asyncio.run(run())
    assert len(events) == 1
    assert events[0]["args"] == ["diag"]
    assert events[0]["level"] == "error"


def test_capture_console_events_collects_until_window_closes():
    from obsidian_mobile_debug import android

    frames = [
        {"id": 1, "result": {}},
        {
            "method": "Runtime.consoleAPICalled",
            "params": {"type": "log", "args": [{"type": "string", "value": "tail"}]},
        },
    ]

    async def run():
        with _cdp_page(frames) as port:
            return await android.capture_console_events(port, 0.3)

    assert [event["text"] for event in asyncio.run(run())] == ["tail"]


def test_ev_ignores_proxy_environment(monkeypatch):
    """CDP is an adb-forwarded localhost port; a proxy can't reach it."""
    from obsidian_mobile_debug import android

    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")

    async def run():
        with _cdp_page([{"id": 1, "result": {"result": {"value": 2}}}]) as port:
            return await android.ev(port, "1 + 1", eval_timeout=5)

    assert asyncio.run(run()) == 2


# ---------- restore/cleanup safety against a fake phone ----------
from fake_phone import (
    ANDROID_ROOT,
    ANDROID_SCRATCH_DIR,
    IOS_SCRATCH_DIR,
    SCRATCH,
    FakePhone,
    fake_device,
    outcome,
)

PLATFORMS = ["ios", "android"]


@pytest.fixture
def build(tmp_path):
    """CLI flags for a built plugin on disk."""
    main, manifest = tmp_path / "main.js", tmp_path / "manifest.json"
    main.write_text("// plugin")
    manifest.write_text("{}")
    return ["--main", str(main), "--manifest", str(manifest)]


def notes(platform):
    return "documents/notes" if platform == "ios" else f"{ANDROID_ROOT}/notes"


def scratch(platform):
    return f"documents/{SCRATCH}" if platform == "ios" else ANDROID_SCRATCH_DIR


def scratch_dir(platform):
    return IOS_SCRATCH_DIR if platform == "ios" else ANDROID_SCRATCH_DIR


def notes_dir(platform):
    return "/Documents/notes" if platform == "ios" else f"{ANDROID_ROOT}/notes"


def verify_args(platform, build, *extra):
    return parse(platform, "verify", "--plugin", "quickadd", *build, *extra)


@pytest.mark.parametrize("platform", PLATFORMS)
def test_verify_cleanup_restores_then_deletes_scratch(platform, build, capsys):
    phone = FakePhone(notes(platform), {notes_dir(platform)})
    args = verify_args(platform, build, "--cleanup")
    assert outcome(verify.run_verify(fake_device(platform, phone), args)) == 0
    assert phone.selected == notes(platform)
    assert phone.dirs == {notes_dir(platform)}
    assert phone.menu == {notes_dir(platform)}, (
        "Obsidian's vault menu still lists the deleted scratch vault"
    )
    assert not phone.starting, "verify returned while Obsidian was still reloading"
    summary = json.loads(capsys.readouterr().out)
    assert summary["assertions"] == {"passed": True, "failures": []}
    assert summary["runtime"]["plugin"]["instantiated"]
    assert summary["cleanup"]["forgot"] == {"forgot": scratch(platform)}


@pytest.mark.parametrize("platform", PLATFORMS)
def test_verify_fails_when_the_plugin_does_not_load(platform, build, capsys):
    phone = FakePhone(notes(platform), {notes_dir(platform)}, plugins=())
    args = verify_args(platform, build)
    assert outcome(verify.run_verify(fake_device(platform, phone), args)) == 2
    summary = json.loads(capsys.readouterr().out)
    assert summary["enable"]["ok"] is False
    assert summary["restore"]["ok"]


@pytest.mark.parametrize("platform", PLATFORMS)
def test_verify_cleanup_refuses_when_started_in_scratch(platform, build, capsys):
    phone = FakePhone(scratch(platform), {notes_dir(platform), scratch_dir(platform)})
    args = verify_args(platform, build, "--cleanup")
    result = outcome(verify.run_verify(fake_device(platform, phone), args))
    assert scratch_dir(platform) in phone.dirs
    assert isinstance(result, OmdError) and "--keep-vault" in str(result)


@pytest.mark.parametrize("platform", PLATFORMS)
def test_cleanup_never_deletes_the_open_vault(platform, build):
    # An incomplete switch never authorizes removal, even when cleanup was requested.
    phone = FakePhone(scratch(platform), {scratch_dir(platform)})
    args = verify_args(platform, build, "--cleanup")
    summary = {"vault": {"name": SCRATCH, "path": scratch_dir(platform)}}
    failures = []
    outcome(
        verify.restore_and_cleanup(
            fake_device(platform, phone),
            args,
            summary,
            failures,
            False,
            None,
            cleanup=True,
        )
    )
    assert scratch_dir(platform) in phone.dirs
    assert summary["cleanup"]["attempted"] is False
    assert failures


def test_ios_cleanup_refuses_name_match_without_recorded_path(build):
    phone = FakePhone(None, {IOS_SCRATCH_DIR}, loaded=SCRATCH)
    args = verify_args("ios", build, "--cleanup")
    summary = {"vault": {"name": SCRATCH, "path": IOS_SCRATCH_DIR}}
    failures = []
    outcome(
        verify.restore_and_cleanup(
            fake_device("ios", phone),
            args,
            summary,
            failures,
            False,
            None,
            cleanup=True,
        )
    )
    assert IOS_SCRATCH_DIR in phone.dirs
    assert summary["cleanup"]["attempted"] is False
    assert failures


def test_android_verify_from_a_fresh_install_returns_to_no_vault(build, capsys):
    phone = FakePhone(None, set(), all_files_access=False)
    args = verify_args("android", build, "--cleanup")
    assert outcome(verify.run_verify(fake_device("android", phone), args)) == 0
    assert phone.vault_name is None and phone.selected is None
    assert phone.dirs == set()
    summary = json.loads(capsys.readouterr().out)
    assert summary["open"]["allFilesAccess"] == "granted"
    assert summary["restore"] == {
        "attempted": True,
        "ok": True,
        "vaultIdentity": {"vaultName": None, "selectedVaultPath": None},
    }


def test_android_verify_ignores_a_selection_obsidian_could_not_open(build, capsys):
    phone = FakePhone(
        ANDROID_SCRATCH_DIR, {ANDROID_SCRATCH_DIR}, all_files_access=False
    )
    args = verify_args("android", build, "--cleanup")
    assert outcome(verify.run_verify(fake_device("android", phone), args)) == 0
    assert phone.selected is None
    assert phone.dirs == set()


def test_android_verify_cleanup_refuses_while_scratch_is_still_loading(
    monkeypatch, build, capsys
):
    from obsidian_mobile_debug import device

    monkeypatch.setattr(device, "RECONNECT_POLL_SECONDS", 0)
    phone = FakePhone(ANDROID_SCRATCH_DIR, {ANDROID_SCRATCH_DIR}, starting=True)
    args = verify_args("android", build, "--cleanup")
    result = outcome(verify.run_verify(fake_device("android", phone), args))
    assert ANDROID_SCRATCH_DIR in phone.dirs
    assert isinstance(result, OmdError) and "--keep-vault" in str(result)


def test_failed_artifact_check_keeps_preexisting_scratch(monkeypatch, build, capsys):
    from obsidian_mobile_debug import ios

    phone = FakePhone("documents/notes", {IOS_SCRATCH_DIR})

    async def corrupted(afc, remote_path, data):
        return {"ok": False}

    monkeypatch.setattr(ios, "afc_put_verified", corrupted)
    args = verify_args("ios", build, "--cleanup")
    assert outcome(verify.run_verify(fake_device("ios", phone), args)) == 2
    summary = json.loads(capsys.readouterr().out)
    assert summary["restore"]["attempted"] is False
    assert IOS_SCRATCH_DIR in phone.dirs, "cleanup deleted scratch without a restore"
    assert summary["cleanup"]["attempted"] is False


@pytest.mark.parametrize("platform", PLATFORMS)
def test_restore_transport_error_keeps_json_and_scratch(platform, build, capsys):
    from websockets.exceptions import WebSocketException

    original = notes(platform)
    phone = FakePhone(original, set())
    evaluate = phone.ev

    def broken_restore(expr):
        if "location.reload" in expr and original in expr:
            raise WebSocketException("disconnect")
        return evaluate(expr)

    phone.ev = broken_restore
    args = verify_args(platform, build, "--cleanup")
    result = outcome(verify.run_verify(fake_device(platform, phone), args))
    summary = json.loads(capsys.readouterr().out)
    assert summary["restore"] == {"attempted": True, "ok": False, "error": "disconnect"}
    assert summary["probes"][0]["ok"]
    assert phone.dirs and result == 2


@pytest.mark.parametrize("platform", PLATFORMS)
def test_same_name_wrong_restore_path_blocks_cleanup(platform, build, capsys):
    original = notes(platform)
    phone = FakePhone(original, set())
    evaluate = phone.ev

    def wrong_vault(expr):
        value = evaluate(expr)
        if "location.reload" in expr and original in expr:
            phone.selected = "/other/notes"
        return value

    phone.ev = wrong_vault
    args = verify_args(platform, build, "--cleanup")
    result = outcome(verify.run_verify(fake_device(platform, phone), args))
    assert phone.dirs, (
        "cleanup deleted scratch after restoring a same-name vault on different storage"
    )
    assert result == 2
    assert not json.loads(capsys.readouterr().out)["restore"]["ok"]


@pytest.mark.parametrize("platform", PLATFORMS)
def test_reload_fails_for_a_plugin_that_does_not_load(platform, capsys):
    """`reload --plugin missing` must exit 2 with ok:false on both platforms."""
    from obsidian_mobile_debug.commands import cmd_reload

    phone = FakePhone(scratch(platform), set())
    args = parse(platform, "reload", "--plugin", "missing")
    result = outcome(cmd_reload(fake_device(platform, phone), args))
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is False
    assert report["instantiated"] is False
    assert result == 2, "reload of a plugin that did not load reported success"


@pytest.mark.parametrize("platform", PLATFORMS)
def test_reload_reports_a_loaded_plugin(platform, capsys):
    from obsidian_mobile_debug.commands import cmd_reload

    phone = FakePhone(scratch(platform), set())
    args = parse(platform, "reload", "--plugin", "quickadd")
    assert outcome(cmd_reload(fake_device(platform, phone), args)) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True


@pytest.mark.parametrize("capture_only", [True, False])
def test_runtime_enable_failure_is_reported(capture_only):
    frames = [
        {"id": 1, "error": {"message": "Runtime disabled"}},
        {"id": 2, "result": {}},
    ]
    with (
        _cdp_page(frames) as port,
        pytest.raises(RuntimeError, match="Runtime disabled"),
    ):
        if capture_only:
            asyncio.run(android.capture_console_events(port, 0.1))
        else:
            asyncio.run(android.ev_with_console(port, "1", drain_seconds=0))


def test_unrelated_events_do_not_extend_eval_deadline():
    import time

    def frames():
        for _ in range(6):
            time.sleep(0.3)
            yield {"method": "Runtime.consoleAPICalled"}
        yield {"id": 1, "result": {"result": {"value": "too late"}}}

    with _cdp_page(frames()) as port, pytest.raises(TimeoutError):
        asyncio.run(android.ev(port, "slow()", eval_timeout=1))


def test_android_no_switch_keeps_preexisting_scratch(build):
    phone = FakePhone(f"{ANDROID_ROOT}/notes", {ANDROID_SCRATCH_DIR})
    args = verify_args("android", build, "--cleanup")
    summary = {"vault": {"name": SCRATCH, "path": ANDROID_SCRATCH_DIR}}
    outcome(
        verify.restore_and_cleanup(
            fake_device("android", phone), args, summary, [], False, None, cleanup=True
        )
    )
    assert ANDROID_SCRATCH_DIR in phone.dirs, (
        "cleanup ran without restoring the original vault"
    )
    assert summary["cleanup"]["attempted"] is False


@pytest.mark.parametrize("platform", PLATFORMS)
def test_verify_rejects_non_disposable_cleanup_before_writes(platform, build):
    phone = FakePhone(notes(platform), set())
    args = verify_args(
        platform, build, "--vault", "Latest", "--confirm-real-vault", "--cleanup"
    )
    result = outcome(verify.run_verify(fake_device(platform, phone), args))
    assert not phone.files, "unsafe cleanup request wrote into a real vault"
    assert isinstance(result, OmdError)


def test_cleanup_transport_failure_emits_completed_verify_phases(build, capsys):
    from websockets.exceptions import WebSocketException

    phone = FakePhone(f"{ANDROID_ROOT}/notes", set())
    evaluate = phone.ev

    def disconnect(expr):
        if "forgot:" in expr:
            raise WebSocketException("disconnect")
        return evaluate(expr)

    phone.ev = disconnect
    args = verify_args("android", build, "--cleanup")
    with pytest.raises(WebSocketException):
        outcome(verify.run_verify(fake_device("android", phone), args))
    output = capsys.readouterr().out
    assert output, "cleanup failure lost the verification JSON"
    summary = json.loads(output)
    assert summary["restore"]["ok"]
    assert summary["probes"][0]["ok"]
    assert summary["error"]


def test_android_verify_removes_its_ephemeral_forward(build, capsys):
    phone = FakePhone(f"{ANDROID_ROOT}/notes", set())
    device = fake_device("android", phone)
    assert outcome(verify.run_verify(device, verify_args("android", build))) == 0
    forwards = [call for call in device.calls if call[0] == "forward"]
    assert forwards[0][:2] == ["forward", "tcp:0"]
    assert forwards[-1] == ["forward", "--remove", "tcp:45678"]
    assert json.loads(capsys.readouterr().out)["device"]["cdpPort"] == 45678
