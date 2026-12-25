"""SDK discovery and the doctor: every problem comes with the command that fixes it."""

import json
import shutil
import threading
import urllib.error

import pytest
from fake_cdp import FakeAdb
from fake_sdk import FakeSdk

from obsidian_mobile_debug import android, android_sdk, android_setup
from obsidian_mobile_debug.cli import main
from obsidian_mobile_debug.errors import OmdError
from obsidian_mobile_debug.timeouts import Deadline


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(android_sdk.Path, "home", lambda: tmp_path / "home")
    monkeypatch.setattr(android_sdk.platform, "system", lambda: "Linux")
    monkeypatch.setenv("OMD_ANDROID_STATE_DIR", str(tmp_path / "state"))
    for name in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        monkeypatch.delenv(name, raising=False)
    kvm = tmp_path / "kvm"
    kvm.touch()
    monkeypatch.setattr(android_sdk, "KVM", kvm)
    return tmp_path / "home"


@pytest.fixture
def sdk(home, tmp_path):
    return FakeSdk(tmp_path)


def doctor(capsys, sdk, *flags):
    code = main(["android", "doctor", "--json", *sdk.flags, *flags])
    report = json.loads(capsys.readouterr().out)
    return code, {check["name"]: check for check in report["checks"]}


# ---------- discovery ----------
def test_sdk_discovery_order(home, tmp_path):
    def found(requested=None, **environ):
        sdk = android_sdk.find_sdk(requested, environ)
        return sdk and (str(sdk.root), sdk.source)

    assert found() is None
    cache = tmp_path / "state/android-sdk"
    cache.mkdir(parents=True)
    assert found() == (str(cache), "standard location")
    standard = home / "Android/Sdk"
    standard.mkdir(parents=True)
    assert found() == (str(standard), "standard location")
    assert found(ANDROID_SDK_ROOT="/b") == ("/b", "$ANDROID_SDK_ROOT")
    assert found(ANDROID_HOME="/a", ANDROID_SDK_ROOT="/b") == ("/a", "$ANDROID_HOME")
    assert found("/c", ANDROID_HOME="/a") == ("/c", "--sdk")


def test_macos_standard_location(home, monkeypatch):
    monkeypatch.setattr(android_sdk.platform, "system", lambda: "Darwin")
    studio = home / "Library/Android/sdk"
    studio.mkdir(parents=True)
    sdk = android_sdk.find_sdk(None, {})
    assert sdk and sdk.root == studio


def test_a_pinned_commandline_tools_version_is_found(sdk):
    (sdk.root / "cmdline-tools/latest").rename(sdk.root / "cmdline-tools/9.0")
    newer = sdk.root / "cmdline-tools/12.0/bin/sdkmanager"
    newer.parent.mkdir(parents=True)
    newer.touch()
    assert android_sdk.Sdk(sdk.root, "").sdkmanager == newer


# ---------- doctor ----------
def test_doctor_passes_with_a_note_when_only_apksigner_is_missing(sdk, capsys):
    code, checks = doctor(capsys, sdk)
    assert code == 0
    assert checks["apksigner"]["status"] == "note"
    assert "build-tools;34.0.0" in checks["apksigner"]["fix"]
    assert {c["status"] for n, c in checks.items() if n != "apksigner"} == {"ok"}


def test_doctor_suggests_a_command_that_uses_the_same_sdk(sdk, capsys):
    assert main(["android", "doctor", *sdk.flags]) == 0
    ready = capsys.readouterr().out.splitlines()[-1]
    assert f"verify --ephemeral --sdk {sdk.root} --apk {sdk.apk} --plugin" in ready


def test_doctor_names_the_install_command_for_each_missing_package(sdk, capsys):
    sdk.adb.unlink()
    sdk.emulator.unlink()
    for image in sdk.image.glob("*/system.img"):
        image.unlink()
    (sdk.root / "licenses/android-sdk-license").unlink()
    code, checks = doctor(capsys, sdk)
    assert code == 2
    prefix = f"{sdk.sdkmanager} --sdk_root={sdk.root} "
    for name, package in (
        ("platform-tools", "platform-tools"),
        ("emulator", "emulator"),
        ("system image", f"'{android_sdk.SYSTEM_IMAGE}'"),
        ("apksigner", "'build-tools;34.0.0'"),
    ):
        assert checks[name]["status"] == "fail", name
        assert checks[name]["fix"] == prefix + package


def test_doctor_without_commandline_tools_falls_back_to_omd_setup(sdk, capsys):
    sdk.sdkmanager.unlink()
    code, checks = doctor(capsys, sdk)
    assert code == 2
    assert checks["cmdline-tools"]["fix"] == (
        f"omd android setup --sdk-only --sdk {sdk.root}"
    )


def test_doctor_without_any_sdk(home, capsys, tmp_path):
    (tmp_path / "o.apk").touch()
    assert main(["android", "doctor", "--apk", str(tmp_path / "o.apk")]) == 2
    output = capsys.readouterr().out
    assert "no Android SDK found" in output
    assert "Fix: omd android setup --sdk-only" in output


def test_doctor_explains_kvm_access(sdk, monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(android_sdk, "KVM", tmp_path / "absent")
    code, checks = doctor(capsys, sdk)
    assert code == 2 and "virtualization" in checks["acceleration"]["fix"]

    monkeypatch.setattr(android_sdk, "KVM", tmp_path / "kvm")
    monkeypatch.setattr(android_sdk.os, "access", lambda *_args: False)
    code, checks = doctor(capsys, sdk)
    assert code == 2 and 'gpasswd -a "$USER" kvm' in checks["acceleration"]["fix"]


def test_doctor_offline_points_to_a_local_apk(sdk, monkeypatch, capsys):
    def offline(*_args, **_kwargs):
        raise urllib.error.URLError("Name or service not known")

    monkeypatch.setattr(android_setup.urllib.request, "urlopen", offline)
    assert main(["android", "doctor", "--sdk", str(sdk.root)]) == 2
    assert "--apk <file>" in capsys.readouterr().out


def test_an_unready_sdk_stops_the_emulator_with_the_same_fix(sdk, capsys):
    sdk.emulator.unlink()
    assert main(["android", "emulator", *sdk.flags, "--", "true"]) == 1
    error = capsys.readouterr().err
    assert f"Fix: {sdk.sdkmanager} --sdk_root={sdk.root} emulator" in error


def test_apksigner_is_installed_into_omds_cache_not_the_users_sdk(sdk, tmp_path):
    before = sorted(sdk.root.rglob("*"))
    _sdk, apksigner = android_sdk.ready_sdk(str(sdk.root))
    assert apksigner.is_relative_to(tmp_path / "state/android-sdk")
    assert sorted(sdk.root.rglob("*")) == before, "omd changed the user's SDK"


def test_sdk_only_setup_installs_without_booting(monkeypatch, capsys, home):
    installed = []
    monkeypatch.setattr(android_setup, "ensure_sdk", installed.append)
    monkeypatch.setattr(android_setup, "setup", lambda _config: pytest.fail("booted"))
    assert main(["android", "setup", "--sdk-only", "--sdk", "/chosen"]) == 0
    assert json.loads(capsys.readouterr().out)["sdkRoot"] == "/chosen"
    assert str(installed[0].sdk_root) == "/chosen"


@pytest.mark.parametrize(
    ("tool", "name"), [("adb", "platform-tools"), ("emulator", "emulator")]
)
def test_doctor_fails_a_tool_that_does_not_run(sdk, capsys, tool, name):
    (sdk.state / f"{tool}-broken").touch()
    code, checks = doctor(capsys, sdk)
    assert code == 2, f"doctor called a broken {tool} ok"
    assert checks[name]["status"] == "fail"
    assert "does not run" in checks[name]["detail"]
    assert "--uninstall" in checks[name]["fix"] and name in checks[name]["fix"]


@pytest.mark.parametrize(
    ("path", "name"),
    [
        ("platform-tools/adb", "platform-tools"),
        ("emulator/emulator", "emulator"),
        ("cmdline-tools/latest/bin/sdkmanager", "cmdline-tools"),
        ("cmdline-tools/latest/bin/avdmanager", "cmdline-tools"),
        ("build-tools/34.0.0/apksigner", "apksigner"),
    ],
)
def test_a_tool_that_is_not_executable_is_caught_before_a_run(
    sdk, tmp_path, capsys, path, name
):
    apksigner = sdk.root / "build-tools/34.0.0/apksigner"
    apksigner.parent.mkdir(parents=True)
    shutil.copy(sdk.state / "apksigner", apksigner)
    tool = sdk.root / path
    tool.chmod(0o644)
    code, checks = doctor(capsys, sdk)
    assert code == 2, f"doctor called a machine ready that cannot run {tool.name}"
    assert checks[name]["status"] == "fail"
    assert checks[name]["fix"] == f"chmod +x {tool}"

    for file in ("main.js", "manifest.json"):
        (tmp_path / file).write_text("{}")
    build = ["--plugin", "demo", "--repo", str(tmp_path)]
    argv = ["android", "verify", "--ephemeral", "--json", *sdk.flags, *build]
    assert main(argv) == 1
    assert f"chmod +x {tool}" in json.loads(capsys.readouterr().err)["error"]


def test_running_a_file_that_is_not_executable_is_a_plain_error(monkeypatch, tmp_path):
    tool = tmp_path / "tool"
    tool.touch(0o644)
    with pytest.raises(OmdError, match=r"chmod \+x"):
        android_setup.run([tool])
    monkeypatch.setenv("ADB", str(tool))
    with pytest.raises(OmdError, match=r"chmod \+x"):
        android.run_adb(["devices"])


def test_doctor_fails_an_apksigner_that_does_not_run(sdk, capsys):
    apksigner = sdk.root / "build-tools/34.0.0/apksigner"
    apksigner.parent.mkdir(parents=True)
    apksigner.write_text("#!/bin/sh\necho broken jar >&2; exit 1\n")
    apksigner.chmod(0o755)
    code, checks = doctor(capsys, sdk)
    assert code == 2 and "broken jar" in checks["apksigner"]["detail"]


def test_apksigner_installs_into_a_managed_sdk_that_lacks_it(home, tmp_path):
    managed = FakeSdk(tmp_path)
    target = tmp_path / "state/android-sdk"
    target.parent.mkdir()
    managed.root.rename(target)
    _sdk, apksigner = android_sdk.ready_sdk(str(target))
    assert apksigner == target / "build-tools/34.0.0/apksigner"


def test_concurrent_first_runs_install_apksigner_once(sdk):
    found, errors = [], []

    def first_run():
        try:
            found.append(android_sdk.ready_sdk(str(sdk.root))[1])
        except Exception as exc:  # noqa: BLE001 - reported by the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=first_run) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == [], "concurrent installs collided"
    assert len(found) == 3
    assert len((sdk.state / "installs").read_text().splitlines()) == 1


@pytest.mark.parametrize(
    "command",
    [
        ["doctor", "--json", "--sdk", "~omd-nosuchuser"],
        ["doctor", "--json", "--apk", "~omd-nosuchuser/o.apk"],
        ["screenshot", "--json", "~omd-nosuchuser/shot.png"],
    ],
)
def test_an_unknown_home_directory_is_a_plain_error(
    home, monkeypatch, tmp_path, capsys, command
):
    FakeAdb(tmp_path, monkeypatch)
    monkeypatch.setattr(android, "Deadline", lambda: Deadline(0))
    assert main(["android", *command]) == 1
    error = json.loads(capsys.readouterr().err)["error"]
    assert "~omd-nosuchuser" in error and "no such user" in error


def test_doctor_prints_a_shared_fix_once(sdk, capsys):
    sdk.sdkmanager.unlink()
    sdk.adb.unlink()
    sdk.emulator.unlink()
    assert main(["android", "doctor", *sdk.flags]) == 2
    fix = f"omd android setup --sdk-only --sdk {sdk.root}"
    assert capsys.readouterr().out.count(fix) == 1


def test_doctor_prints_no_placeholder_a_shell_would_misread(sdk, capsys):
    main(["android", "doctor", *sdk.flags])
    assert "<" not in capsys.readouterr().out
