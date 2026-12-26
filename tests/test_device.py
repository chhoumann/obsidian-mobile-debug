"""The shared logic over ``Device``: waiting out reloads and enabling plugins."""

import asyncio
import json
import shutil
import subprocess

import pytest
from fake_phone import (
    SCRATCH,
    FakeAndroid,
    FakePage,
    FakePhone,
    assert_runs_on_both_platforms,
)

from obsidian_mobile_debug import android, device, ios
from obsidian_mobile_debug import provision as prov
from obsidian_mobile_debug.errors import DeviceError, OmdError
from obsidian_mobile_debug.probes import load_probe
from obsidian_mobile_debug.timeouts import Deadline


class FlakyPhone(FakePhone):
    """Raises the queued exceptions from page reads before answering normally."""

    def __init__(self, failures):
        super().__init__(f"/storage/emulated/0/Documents/{SCRATCH}", set())
        self.failures = list(failures)

    def ev(self, expr):
        if self.failures:
            raise self.failures.pop(0)
        return super().ev(expr)


def wait_for_scratch(phone, monkeypatch):
    monkeypatch.setattr(device, "RECONNECT_POLL_SECONDS", 0)
    fake = FakeAndroid(phone)

    async def run():
        async with fake.connect():
            return await device.in_vault(fake, _name, expected=SCRATCH)

    return asyncio.run(run())


async def _name(_page, identity):
    return identity["vaultName"]


def test_vault_wait_retries_a_websocket_closed_by_the_reload(monkeypatch):
    from websockets.exceptions import ConnectionClosedError

    phone = FlakyPhone(
        [
            ConnectionClosedError(None, None),
            DeviceError("No CDP 'page' target found."),
            RuntimeError("ReferenceError: app is not defined"),
        ]
    )
    assert wait_for_scratch(phone, monkeypatch) == SCRATCH
    assert not phone.failures


@pytest.mark.parametrize(
    "stop",
    [SystemExit(1), KeyboardInterrupt(), OmdError("Another OMD process owns the lock")],
)
def test_vault_wait_never_swallows_an_exit_or_a_refusal(monkeypatch, stop):
    phone = FlakyPhone([stop])
    with pytest.raises(type(stop)):
        wait_for_scratch(phone, monkeypatch)


def test_vault_wait_names_the_attempts_when_it_gives_up(monkeypatch):
    monkeypatch.setattr(device, "Deadline", lambda: Deadline(0))
    phone = FakePhone("/storage/emulated/0/Documents/notes", set())
    with pytest.raises(DeviceError, match=f"Vault '{SCRATCH}' did not open") as excinfo:
        wait_for_scratch(phone, monkeypatch)
    assert "open vault is 'notes'" in str(excinfo.value)


@pytest.mark.parametrize(
    ("result", "ok"),
    [
        ({"enabled": True, "instantiated": True}, True),
        ({"enabled": True, "instantiated": False}, False),
        ({"enabled": False, "instantiated": True}, False),
        ({"error": "Error: boom"}, False),
    ],
)
def test_reload_plugin_is_ok_only_when_enabled_and_instantiated(result, ok):
    class Page(FakePage):
        async def eval(self, expr, **_kwargs):
            return result

    assert asyncio.run(device.reload_plugin(Page(None), "quickadd"))["ok"] is ok


def test_wedged_adb_fails_instead_of_hanging(monkeypatch, tmp_path):
    adb = tmp_path / "adb"
    adb.write_text("#!/bin/sh\nexec sleep 30\n")
    adb.chmod(0o755)
    monkeypatch.setenv("ADB", str(adb))
    with pytest.raises(DeviceError, match="did not finish within 0s"):
        android.run_adb(["devices"], timeout=0.2)


@pytest.mark.skipif(not shutil.which("node"), reason="runs the page JavaScript in Node")
@pytest.mark.parametrize(
    ("page", "settled"),
    [
        ("{app: undefined, screen: null}", False),
        ("{app: undefined, screen: {}}", True),
        ("{app: {vault}, screen: null}", False),
        ("{app: {vault, workspace: {layoutReady: false}}, screen: null}", False),
        ("{app: {vault, workspace: {layoutReady: true}}, screen: null}", True),
    ],
    ids=["starting", "onboarding", "no-workspace", "loading-workspace", "ready"],
)
def test_a_vault_is_settled_only_once_its_workspace_and_plugins_loaded(page, settled):
    script = f"""
        const vault = {{getName: () => "scratch"}};
        const page = {page};
        globalThis.window = {{app: page.app}};
        globalThis.document = {{querySelector: () => page.screen}};
        globalThis.localStorage = {{getItem: () => null}};
        console.log(JSON.stringify({device.VAULT_STATE_JS}));
    """
    output = subprocess.run(
        ["node", "-e", script], check=True, capture_output=True, text=True
    ).stdout
    assert json.loads(output)["settled"] is settled, (
        "omd would act on a vault whose workspace is still loading"
    )


@pytest.mark.skipif(not shutil.which("node"), reason="runs the page JavaScript in Node")
@pytest.mark.parametrize(
    "expr",
    [
        prov.RELOAD_JS,
        prov.CLOSE_VAULT_JS,
        prov.open_vault_js("documents/scratch"),
        prov.open_vault_js("documents/scratch", trust_plugins=True),
        prov.forget_vault_js("documents/scratch"),
        device.VAULT_STATE_JS,
        ios.ERROR_HOOK_JS,
        load_probe("core_smoke"),
    ],
    ids=["reload", "close", "open", "trust", "forget", "state", "hook", "core_smoke"],
)
def test_omd_sends_javascript_both_platforms_can_run(expr):
    assert_runs_on_both_platforms(expr)


@pytest.mark.skipif(not shutil.which("node"), reason="runs the page JavaScript in Node")
def test_the_check_rejects_what_either_platform_cannot_run():
    with pytest.raises(AssertionError, match="'ios'"):
        assert_runs_on_both_platforms("1; 2")
    with pytest.raises(AssertionError, match="'android'"):
        assert_runs_on_both_platforms("await 1")


@pytest.mark.skipif(not shutil.which("node"), reason="runs the page JavaScript in Node")
@pytest.mark.parametrize(
    "reload_js",
    [prov.RELOAD_JS, prov.CLOSE_VAULT_JS, prov.open_vault_js("documents/scratch")],
    ids=["reload", "close", "open"],
)
def test_a_page_about_to_reload_is_not_settled(reload_js):
    script = f"""
        globalThis.window = {{app: {{workspace: {{layoutReady: true}}}}}};
        globalThis.localStorage = {{
            getItem: () => null, setItem: () => {{}}, removeItem: () => {{}},
        }};
        globalThis.setTimeout = () => {{}};
        {reload_js};
        console.log(JSON.stringify({device.VAULT_STATE_JS}));
    """
    output = subprocess.check_output(["node", "-e", script], text=True)
    assert json.loads(output)["settled"] is False, (
        "omd would take the page it is reloading for the reloaded one"
    )
