"""iOS pure helpers: backup path derivation, vault guards, file resolution."""

import argparse
import asyncio
import json
import sys
import types
from pathlib import Path

import pytest
from fake_phone import IOS_SCRATCH_DIR, SCRATCH, FakeIOS, FakePhone, outcome

from obsidian_mobile_debug import device, ios
from obsidian_mobile_debug import provision as prov
from obsidian_mobile_debug.cli import build_parser
from obsidian_mobile_debug.commands import cmd_provision
from obsidian_mobile_debug.errors import DeviceError, OmdError


def test_backup_root_env_override(monkeypatch, tmp_path):
    monkeypatch.setenv("OMD_BACKUP_DIR", str(tmp_path / "bk"))
    assert ios.backup_root() == tmp_path / "bk"


def test_backup_root_default(monkeypatch):
    monkeypatch.delenv("OMD_BACKUP_DIR", raising=False)
    assert ios.backup_root() == Path.home() / ".obsidian-mobile-debug" / "backups"


def test_backup_dir_for_layout(monkeypatch, tmp_path):
    monkeypatch.setenv("OMD_BACKUP_DIR", str(tmp_path))
    got = ios.backup_dir_for("udid-123", "scratch", "dataview", "20260101T000000Z")
    assert got == tmp_path / "udid-123" / "scratch" / "dataview" / "20260101T000000Z"


def test_backup_dir_for_sanitizes_segments(monkeypatch, tmp_path):
    monkeypatch.setenv("OMD_BACKUP_DIR", str(tmp_path))
    got = ios.backup_dir_for("dev/../id", "va ult", "plug in", "stamp")
    assert got == tmp_path / "dev-..-id" / "va-ult" / "plug-in" / "stamp"


def test_plugin_dir_for():
    assert (
        ios.plugin_dir_for("/Documents/notes", "dataview")
        == "/Documents/notes/.obsidian/plugins/dataview"
    )


def test_looks_like_test_vault():
    assert prov.looks_like_test_vault("ScratchVault")
    assert not prov.looks_like_test_vault("notes")
    assert prov.looks_like_test_vault("notes", expected="notes")


def test_guard_real_vault_blocks_real():
    args = argparse.Namespace(confirm_real_vault=False, test_vault=None)
    with pytest.raises(OmdError):
        device.guard_real_vault("notes", args, "deploy")


def test_guard_real_vault_allows_flag():
    args = argparse.Namespace(confirm_real_vault=True, test_vault=None)
    device.guard_real_vault("notes", args, "deploy")  # no raise


def test_resolve_plugin_files_from_repo(tmp_path):
    (tmp_path / "main.js").write_text("//", encoding="utf-8")
    (tmp_path / "manifest.json").write_text("{}", encoding="utf-8")
    args = argparse.Namespace(main=None, manifest=None, styles=None, repo=str(tmp_path))
    files = device.resolve_plugin_files(args)
    assert set(files) == {"main.js", "manifest.json"}


def test_resolve_plugin_files_includes_styles(tmp_path):
    (tmp_path / "main.js").write_text("//", encoding="utf-8")
    (tmp_path / "manifest.json").write_text("{}", encoding="utf-8")
    (tmp_path / "styles.css").write_text("/* */", encoding="utf-8")
    args = argparse.Namespace(main=None, manifest=None, styles=None, repo=str(tmp_path))
    assert "styles.css" in device.resolve_plugin_files(args)


def test_resolve_plugin_files_from_build_subdir(tmp_path):
    (tmp_path / "build").mkdir()
    (tmp_path / "build" / "main.js").write_text("//", encoding="utf-8")
    (tmp_path / "manifest.json").write_text("{}", encoding="utf-8")
    args = argparse.Namespace(main=None, manifest=None, styles=None, repo=str(tmp_path))
    files = device.resolve_plugin_files(args)
    assert files["main.js"].endswith("build/main.js")


def test_resolve_plugin_files_needs_repo_or_main():
    args = argparse.Namespace(main=None, manifest=None, styles=None, repo=None)
    with pytest.raises(OmdError):
        device.resolve_plugin_files(args)


def _app(bundle, name):
    return types.SimpleNamespace(bundle=bundle, name=name)


def test_app_matches_bundle_exact():
    assert ios.app_matches_bundle(_app("com.example.app", "Example"), "com.example.app")


def test_app_matches_bundle_default_name_fallback():
    # Obsidian may not report bundle == md.obsidian; name fallback applies
    # only for the default bundle.
    app = _app("com.apple.WebKit.WebContent", "Obsidian")
    assert ios.app_matches_bundle(app, ios.DEFAULT_BUNDLE)


def test_app_matches_bundle_non_default_is_strict():
    # An explicit --bundle for another app must not silently match Obsidian.
    app = _app("com.apple.WebKit.WebContent", "Obsidian")
    assert not ios.app_matches_bundle(app, "com.example.app")


def test_safe_segment():
    assert ios.safe_segment("a/b c") == "a-b-c"
    assert ios.safe_segment("///") == "unknown"


def test_guard_real_vault_includes_identity_when_available():
    from obsidian_mobile_debug import provision as prov

    args = argparse.Namespace(confirm_real_vault=False, test_vault=None)
    identity = prov.vault_identity(
        "notes",
        "/var/mobile/Library/Mobile Documents/iCloud~md~obsidian/Documents/notes",
    )
    with pytest.raises(OmdError) as excinfo:
        device.guard_real_vault("notes", args, "deploy", identity)
    message = str(excinfo.value)
    assert "Vault identity:" in message
    assert "icloud" in message
    assert "Mobile Documents" in message


def test_cmd_provision_remove_deletes_scratch_while_another_vault_is_open(
    monkeypatch, capsys
):
    phone = FakePhone("documents/notes", {"/Documents/notes", IOS_SCRATCH_DIR})
    args = build_parser().parse_args(
        ["ios", "provision", "--remove", "--vault", SCRATCH]
    )
    assert outcome(cmd_provision(FakeIOS(phone), args)) == 0
    assert phone.dirs == {"/Documents/notes"}


def test_cmd_provision_remove_refuses_the_open_vault():
    phone = FakePhone(f"documents/{SCRATCH}", {IOS_SCRATCH_DIR})
    args = build_parser().parse_args(
        ["ios", "provision", "--remove", "--vault", SCRATCH]
    )
    result = outcome(cmd_provision(FakeIOS(phone), args))
    assert IOS_SCRATCH_DIR in phone.dirs
    assert isinstance(result, OmdError) and "Open another vault" in str(result)


def test_cmd_provision_remove_refuses_name_match_without_recorded_path():
    phone = FakePhone(None, {IOS_SCRATCH_DIR}, loaded=SCRATCH)
    args = build_parser().parse_args(
        ["ios", "provision", "--remove", "--vault", SCRATCH]
    )
    result = outcome(cmd_provision(FakeIOS(phone), args))
    assert IOS_SCRATCH_DIR in phone.dirs
    assert isinstance(result, OmdError) and "Open another vault" in str(result)


def test_slow_inspector_poll_counts_towards_eval_deadline():

    class SlowInspector:
        async def runtime_evaluate(self, expression, return_by_value):
            if expression.startswith("JSON.stringify"):
                await asyncio.sleep(0.1)
                return '{"ok":"42"}'

    with pytest.raises(TimeoutError, match="eval timed out"):
        asyncio.run(ios.ev(SlowInspector(), "slow()", eval_timeout=0.03))


def test_missing_ios_dependency_explains_extra(monkeypatch):

    monkeypatch.setitem(sys.modules, "pymobiledevice3.lockdown", None)
    with pytest.raises(OmdError, match="--extra ios"):
        ios.dispatch(build_parser().parse_args(["ios", "pages"]))


def test_cmd_provision_open_switches_into_a_sibling_scratch_vault(capsys, tmp_path):
    (tmp_path / "main.js").write_text("// plugin")
    (tmp_path / "manifest.json").write_text("{}")
    phone = FakePhone("documents/notes", {"/Documents/notes"})
    args = build_parser().parse_args(
        ["ios", "provision", "--plugin", "quickadd", "--repo", str(tmp_path), "--open"]
    )
    assert outcome(cmd_provision(FakeIOS(phone), args)) == 0
    report = json.loads(capsys.readouterr().out)
    assert phone.selected == f"documents/{SCRATCH}"
    assert report["opened"]["opened"] == phone.selected
    assert report["storageKind"] == "app-container"
    assert all(entry["ok"] for entry in report["plugin"]["pushed"].values())
    assert phone.files[f"{IOS_SCRATCH_DIR}/.obsidian/plugins/quickadd/main.js"]


def test_device_policy_uses_the_app_container_sibling():
    phone_device = FakeIOS(FakePhone(None, set()))
    identity = phone_device.vault_identity("notes", "documents/notes")
    assert phone_device.vault_dir(SCRATCH) == IOS_SCRATCH_DIR
    assert phone_device.open_path(identity, SCRATCH) == f"documents/{SCRATCH}"
    assert phone_device.vault_may_be_open(
        phone_device.vault_identity(SCRATCH, f"documents/{SCRATCH}"), SCRATCH
    )
    with pytest.raises(OmdError, match="icloud"):
        phone_device.open_path(
            phone_device.vault_identity(
                "notes", "/var/mobile/Library/Mobile Documents/iCloud~md~obsidian/notes"
            ),
            SCRATCH,
        )


def test_bounded_afc_fails_a_wedged_request(monkeypatch):
    import functools

    def path_checked(method):
        # pymobiledevice3 decorates its AFC methods: they are not coroutine
        # functions, but calling one returns a coroutine or async generator.
        @functools.wraps(method)
        def wrapper(self, *args, **kwargs):
            return method(self, *args, **kwargs)

        return wrapper

    class Wedged:
        @path_checked
        async def get_file_contents(self, path):
            await asyncio.sleep(10)

        @path_checked
        async def walk(self, path):
            yield path, [], []
            await asyncio.sleep(10)
            yield path, [], []

    monkeypatch.setattr(ios, "timeout_seconds", lambda: 0.01)
    afc = ios.BoundedAFC(Wedged())
    with pytest.raises(DeviceError, match="AFC get_file_contents got no reply"):
        asyncio.run(afc.get_file_contents("/Documents/x"))

    async def drain():
        return [entry async for entry in afc.walk("/Documents")]

    with pytest.raises(DeviceError, match="AFC walk got no reply"):
        asyncio.run(drain())


def test_ios_device_selection_refuses_to_guess(monkeypatch):

    attached = [types.SimpleNamespace(serial=udid) for udid in ("AAA", "BBB", "AAA")]
    connected = []

    async def list_devices():
        return attached

    async def create_using_usbmux(serial):
        connected.append(serial)
        return types.SimpleNamespace(udid=serial)

    monkeypatch.setitem(
        sys.modules,
        "pymobiledevice3.lockdown",
        types.SimpleNamespace(create_using_usbmux=create_using_usbmux),
    )
    monkeypatch.setitem(
        sys.modules,
        "pymobiledevice3.usbmux",
        types.SimpleNamespace(list_devices=list_devices),
    )
    monkeypatch.delenv("OMD_DEVICE", raising=False)
    args = build_parser().parse_args(["ios", "pages"])
    with pytest.raises(OmdError, match="2 iPhones are attached: AAA, BBB") as excinfo:
        asyncio.run(ios.open_device(args))
    assert "--device" in str(excinfo.value)
    assert connected == []

    args = build_parser().parse_args(["ios", "pages", "--device", "BBB"])
    assert asyncio.run(ios.open_device(args)).id == "BBB"
    monkeypatch.setenv("OMD_DEVICE", "AAA")
    args = build_parser().parse_args(["ios", "pages"])
    assert asyncio.run(ios.open_device(args)).id == "AAA"
    assert connected == ["BBB", "AAA"]


def test_large_expression_sent_in_one_inspector_request():

    requests = []
    expr = json.dumps("📱 ' \\ " * 2048, ensure_ascii=False)

    class Inspector:
        async def runtime_evaluate(self, expression, return_by_value):
            requests.append(expression)
            if expression.startswith("JSON.stringify"):
                return '{"ok":"42"}'

    assert asyncio.run(ios.ev(Inspector(), expr)) == 42
    kickoff, poll = requests
    assert json.dumps(expr) in kickoff
    assert poll.startswith("JSON.stringify")


OBSIDIAN = _app("md.obsidian", "Obsidian")
OTHER = _app("com.example.app", "Other")
APP_LIST = "_rpc_reportConnectedApplicationList:"


@pytest.fixture
def discover(monkeypatch):
    """Run page discovery while the phone reports ``events``: (selector, apps, pages)."""

    class Service:
        def __init__(self, lockdown):
            self._recv_task = asyncio.create_task(asyncio.Event().wait())
            self.connected_application = {}
            self.application_pages = {}

        async def _get_connected_applications(self):
            pass

        async def _handle_recv(self, plist):
            self.connected_application.update(plist["apps"])
            self.application_pages.update(plist["pages"])

    module = types.ModuleType("pymobiledevice3.services.webinspector")
    monkeypatch.setattr(module, "WebinspectorService", Service, raising=False)
    monkeypatch.setattr(
        module, "ApplicationPage", lambda app, page: (app, page), raising=False
    )
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setattr(ios, "APP_LISTING_SECONDS", 0.05)
    monkeypatch.setattr(ios, "NO_PAGE_SECONDS", 0.3, raising=False)

    def run(*events, then_after=0.0, then=()):
        async def scenario():
            inspector = ios._inspector(None)
            result = asyncio.create_task(inspector.pages("md.obsidian"))

            async def report(reported):
                for selector, apps, pages in reported:
                    await asyncio.sleep(0)
                    assert not result.done(), "discovery ended before the phone did"
                    await inspector._handle_recv(
                        {"__selector": selector, "apps": apps, "pages": pages}
                    )

            await report(events)
            if then:
                await asyncio.sleep(then_after)
                await report(then)
            try:
                return await asyncio.wait_for(result, 2)
            finally:
                inspector._recv_task.cancel()

        return asyncio.run(scenario())

    return run


def test_page_discovery_waits_for_every_listing(discover):
    pages = discover(
        (APP_LIST, {"a": OBSIDIAN, "b": OTHER}, {}),
        ("_rpc_applicationSentListing:", {}, {"b": {}}),
        ("_rpc_applicationSentListing:", {}, {"a": {1: "Vault"}}),
    )
    assert pages == [(OBSIDIAN, "Vault")]


def test_page_discovery_ends_when_no_app_is_open(discover):
    assert discover((APP_LIST, {}, {})) == []


def test_a_suspended_app_that_never_lists_its_pages_does_not_block_obsidian(discover):
    pages = discover(
        (APP_LIST, {"b": OTHER}, {}),
        ("_rpc_applicationConnected:", {"a": OBSIDIAN}, {}),
        ("_rpc_applicationSentListing:", {}, {"a": {1: "Vault"}}),
    )
    assert pages == [(OBSIDIAN, "Vault")]


def test_obsidian_is_found_when_it_connects_after_the_other_apps_listed(discover):
    pages = discover(
        (APP_LIST, {"b": OTHER}, {"b": {}}),
        ("_rpc_applicationConnected:", {"a": OBSIDIAN}, {}),
        ("_rpc_applicationSentListing:", {}, {"a": {1: "Vault"}}),
    )
    assert pages == [(OBSIDIAN, "Vault")]


@pytest.mark.parametrize(
    ("first", "then"),
    [
        (
            [(APP_LIST, {"b": OTHER}, {"b": {}})],
            [
                ("_rpc_applicationConnected:", {"a": OBSIDIAN}, {}),
                ("_rpc_applicationSentListing:", {}, {"a": {1: "Vault"}}),
            ],
        ),
        (
            [(APP_LIST, {"a": OBSIDIAN}, {"a": {}})],
            [("_rpc_applicationSentListing:", {}, {"a": {1: "Vault"}})],
        ),
    ],
    ids=["not announced yet", "no page yet"],
)
def test_page_discovery_gives_a_starting_obsidian_time(discover, first, then):
    pages = discover(*first, then_after=0.15, then=then)
    assert pages == [(OBSIDIAN, "Vault")]


def test_an_obsidian_that_wakes_up_gets_the_same_time_to_show_its_page(discover):
    pages = discover(
        (APP_LIST, {"a": OBSIDIAN}, {}),
        then_after=0.4,
        then=[
            ("_rpc_applicationSentListing:", {}, {"a": {}}),
            ("_rpc_applicationSentListing:", {}, {"a": {1: "Vault"}}),
        ],
    )
    assert pages == [(OBSIDIAN, "Vault")]


def test_page_discovery_waits_for_a_busy_obsidian(discover):
    pages = discover(
        (APP_LIST, {"a": OBSIDIAN}, {}),
        then_after=0.2,
        then=[("_rpc_applicationSentListing:", {}, {"a": {1: "Vault"}})],
    )
    assert pages == [(OBSIDIAN, "Vault")]
