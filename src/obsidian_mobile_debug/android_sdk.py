"""Find the Android SDK on this machine and check it can run a throwaway emulator.

``omd android doctor`` prints these checks; ``ready_sdk`` runs the same ones
before a throwaway emulator boots, so both name the same problem and the same
fix. Nothing here changes the SDK it finds: the one tool omd may install
itself (apksigner) goes into omd's own cache.
"""

from __future__ import annotations

import os
import platform
import re
import shlex
import shutil
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

from .android_setup import (
    SetupError,
    default_state_dir,
    host_abi,
    latest_obsidian_asset,
    run,
    sdk_lock,
)
from .paths import user_path

API = 34
SYSTEM_IMAGE = f"system-images;android-{API};google_apis;{host_abi()}"
BUILD_TOOLS = f"build-tools;{API}.0.0"
KVM = Path("/dev/kvm")


@dataclass(frozen=True)
class Check:
    name: str
    status: Literal["ok", "note", "fail"]
    detail: str
    fix: str | None = None


@dataclass(frozen=True)
class Sdk:
    """An SDK location. Its tools may be missing: ``check_sdk`` reports that."""

    root: Path
    source: str

    @property
    def adb(self) -> Path:
        return self.root / "platform-tools" / "adb"

    @property
    def emulator(self) -> Path:
        return self.root / "emulator" / "emulator"

    @property
    def avdmanager(self) -> Path:
        return self._commandline_tool("avdmanager")

    @property
    def sdkmanager(self) -> Path:
        return self._commandline_tool("sdkmanager")

    @property
    def apksigner(self) -> Path | None:
        """The newest apksigner here or in the SDK omd manages itself."""
        found = [
            path
            for root in (self.root, _omd_sdk_root())
            for path in root.glob("build-tools/*/apksigner")
        ]
        return max(found, key=lambda path: _version(path.parent), default=None)

    def install_command(self, package: str) -> str:
        if not self.sdkmanager.is_file():
            return shlex.join(
                ["omd", "android", "setup", "--sdk-only", "--sdk", str(self.root)]
            )
        return shlex.join([str(self.sdkmanager), f"--sdk_root={self.root}", package])

    def reinstall_command(self, package: str) -> str:
        # sdkmanager skips a package it lists as installed, even a broken one.
        if not self.sdkmanager.is_file():
            return self.install_command(package)
        remove = shlex.join(
            [str(self.sdkmanager), f"--sdk_root={self.root}", "--uninstall", package]
        )
        return f"{remove} && {self.install_command(package)}"

    def _commandline_tool(self, name: str) -> Path:
        latest = self.root / "cmdline-tools" / "latest" / "bin" / name
        if latest.is_file():
            return latest
        # Installing a pinned version leaves cmdline-tools/<version> instead.
        pinned = self.root.glob(f"cmdline-tools/*/bin/{name}")
        return max(pinned, key=lambda path: _version(path.parents[1]), default=latest)


def _version(directory: Path) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", directory.name))


def _omd_sdk_root() -> Path:
    return default_state_dir() / "android-sdk"


def find_sdk(
    requested: str | None = None, environ: Mapping[str, str] = os.environ
) -> Sdk | None:
    """The SDK named by --sdk or the environment, else the first standard one."""
    if requested:
        return Sdk(user_path(requested).absolute(), "--sdk")
    for name in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        if environ.get(name):
            return Sdk(user_path(environ[name]).absolute(), f"${name}")
    standard = (
        [
            Path.home() / "Library/Android/sdk",
            Path("/opt/homebrew/share/android-commandlinetools"),
        ]
        if platform.system() == "Darwin"
        else [Path.home() / "Android/Sdk"]
    )
    for root in (*standard, _omd_sdk_root()):
        if root.is_dir():
            return Sdk(root, "standard location")
    return None


# ---------- checks ----------
def _tool_output(*command: str | Path) -> tuple[bool, str]:
    try:
        result = run(command, check=False, timeout=60)
    except SetupError as exc:
        return False, str(exc)
    return result.returncode == 0, result.stdout.strip()


def _not_executable(name: str, tool: Path) -> Check | None:
    if os.access(tool, os.X_OK):
        return None
    fix = shlex.join(["chmod", "+x", str(tool)])
    return Check(name, "fail", f"{tool.name} is not executable", fix)


def _check_package(sdk: Sdk, package: str, tool: Path, flag: str, label: str) -> Check:
    """Whether one SDK package's tool is there and runs."""
    if not tool.is_file():
        return Check(
            package, "fail", f"{tool.name} is missing", sdk.install_command(package)
        )
    if problem := _not_executable(package, tool):
        return problem
    ok, output = _tool_output(tool, flag)
    if not ok:
        reason = output.splitlines()[-1] if output else "no output"
        return Check(
            package,
            "fail",
            f"{tool.name} does not run: {reason}",
            sdk.reinstall_command(package),
        )
    version = re.search(rf"{label}ersion (\S+)", output, re.MULTILINE)
    return Check(package, "ok", version[1] if version else "unknown version")


def _check_adb(sdk: Sdk) -> Check:
    return _check_package(sdk, "platform-tools", sdk.adb, "version", "^V")


def _check_emulator(sdk: Sdk) -> Check:
    return _check_package(sdk, "emulator", sdk.emulator, "-version", "emulator v")


def _check_commandline_tools(sdk: Sdk) -> Check:
    name = "cmdline-tools"
    if not (sdk.sdkmanager.is_file() and sdk.avdmanager.is_file()):
        return Check(
            name,
            "fail",
            "sdkmanager and avdmanager are missing",
            sdk.install_command("cmdline-tools;latest"),
        )
    for tool in (sdk.sdkmanager, sdk.avdmanager):
        if problem := _not_executable(name, tool):
            return problem
    # Running it also proves a new enough Java is installed.
    ok, output = _tool_output(sdk.sdkmanager, "--version")
    if ok and output:
        return Check(name, "ok", output.splitlines()[-1].strip())
    return Check(
        name,
        "fail",
        "sdkmanager does not run; it needs Java 21 or later",
        "brew install openjdk@21"
        if platform.system() == "Darwin"
        else "sudo apt-get install openjdk-21-jre-headless",
    )


def _check_acceleration(sdk: Sdk) -> Check:
    name = "acceleration"
    if platform.system() == "Linux":
        if not KVM.exists():
            return Check(
                name,
                "fail",
                "/dev/kvm does not exist, so Android would take 15 minutes or more to boot",
                "Turn on virtualization in the BIOS, or nested virtualization for a VM. "
                "Without it, use: omd android setup --acceleration off",
            )
        if not os.access(KVM, os.R_OK | os.W_OK):
            return Check(
                name,
                "fail",
                "your user cannot open /dev/kvm; after the fix, log out and back in",
                'sudo gpasswd -a "$USER" kvm',
            )
    if not sdk.emulator.is_file():
        return Check(name, "note", "checked once the emulator is installed")
    ok, output = _tool_output(sdk.emulator, "-accel-check")
    detail = next(
        (line for line in output.splitlines() if "usable" in line or " " in line),
        "available" if ok else "unavailable",
    )
    return Check(
        name,
        "ok" if ok else "fail",
        detail,
        None if ok else f"{shlex.quote(str(sdk.emulator))} -accel-check",
    )


def _check_system_image(sdk: Sdk) -> Check:
    name = "system image"
    directory = sdk.root.joinpath(*SYSTEM_IMAGE.split(";"))
    if (directory / "system.img").is_file():
        return Check(name, "ok", SYSTEM_IMAGE)
    return Check(
        name,
        "fail",
        f"Android 14 is not installed ({SYSTEM_IMAGE})",
        sdk.install_command(SYSTEM_IMAGE),
    )


def _check_apksigner(sdk: Sdk) -> Check:
    name = "apksigner"
    if apksigner := sdk.apksigner:
        if problem := _not_executable(name, apksigner):
            return problem
        version = apksigner.parent.name
        ok, output = _tool_output(apksigner, "--version")
        if ok:
            return Check(name, "ok", f"build-tools {version}")
        reason = output.splitlines()[-1] if output else "no output"
        return Check(
            name,
            "fail",
            f"apksigner does not run: {reason}",
            sdk.reinstall_command(f"build-tools;{version}"),
        )
    fix = sdk.install_command(BUILD_TOOLS)
    if not (sdk.root / "licenses" / "android-sdk-license").is_file():
        return Check(name, "fail", "build-tools are not installed", fix)
    return Check(
        name,
        "note",
        f"not in this SDK; the first run installs it into {_omd_sdk_root()}",
        fix,
    )


def check_sdk(sdk: Sdk | None) -> list[Check]:
    if sdk is None:
        return [
            Check(
                "SDK",
                "fail",
                "no Android SDK found in ANDROID_HOME, ANDROID_SDK_ROOT or the "
                "standard locations; pass --sdk if yours is elsewhere",
                "omd android setup --sdk-only",
            )
        ]
    if not sdk.root.is_dir():
        return [
            Check(
                "SDK",
                "fail",
                f"{sdk.root} (from {sdk.source}) does not exist; correct the path, "
                "or install an SDK there",
                sdk.install_command("cmdline-tools;latest"),
            )
        ]
    return [
        Check("SDK", "ok", f"{sdk.root} (from {sdk.source})"),
        _check_commandline_tools(sdk),
        _check_adb(sdk),
        _check_emulator(sdk),
        _check_acceleration(sdk),
        _check_system_image(sdk),
        _check_apksigner(sdk),
    ]


def check_apk(apk: str | None) -> Check:
    name = "Obsidian APK"
    if apk:
        path = user_path(apk)
        if path.is_file():
            return Check(name, "ok", f"{path} (signature checked at install)")
        return Check(name, "fail", f"{path} does not exist", "Correct the --apk path")
    try:
        asset = latest_obsidian_asset()
    except SetupError as exc:
        problem, _, fix = str(exc).partition("\n")
        return Check(name, "fail", problem, fix)
    cached = (default_state_dir() / "downloads" / asset.name).is_file()
    return Check(
        name,
        "ok",
        f"{asset.version}, {'cached' if cached else 'downloaded on first run'}",
    )


def _render(checks: list[Check]) -> str:
    lines = []
    shown: set[str] = set()
    for check in checks:
        label = "FAIL" if check.status == "fail" else check.status
        lines.append(f"  {label:<4}  {check.name:<14}  {check.detail}")
        # One command can fix several checks.
        if check.fix and check.fix not in shown:
            shown.add(check.fix)
            verb = "Fix" if check.status == "fail" else "Or install it yourself"
            lines.append(f"{'':24}{verb}: {check.fix}")
    return "\n".join(lines)


# ---------- entry points ----------
def doctor(args: Any) -> int:
    from .commands import print_json

    sdk = find_sdk(args.sdk)
    checks = [*check_sdk(sdk), check_apk(args.apk)]
    ok = all(check.status != "fail" for check in checks)
    if args.json:
        print_json({"ok": ok, "checks": [asdict(check) for check in checks]})
    else:
        chosen = "".join(
            f" --{name} {shlex.quote(value)}"
            for name, value in (("sdk", args.sdk), ("apk", args.apk))
            if value
        )
        print(_render(checks))
        print(
            f"\nReady: omd android verify --ephemeral{chosen} --plugin my-plugin --repo ."
            if ok
            else f"\nNot ready. Run each fix, then: omd android doctor{chosen}"
        )
    return 0 if ok else 2


def ready_sdk(requested: str | None) -> tuple[Sdk, Path]:
    """An SDK that passes every check, and an apksigner to go with it."""
    sdk = find_sdk(requested)
    problems = [check for check in check_sdk(sdk) if check.status == "fail"]
    if sdk is None or problems:
        raise SetupError(
            "This machine cannot run a throwaway Android emulator yet.\n"
            f"{_render(problems)}\n"
            "Run each fix, then check with `omd android doctor`."
        )
    return sdk, sdk.apksigner or _install_apksigner(sdk)


def _install_apksigner(sdk: Sdk) -> Path:
    root = _omd_sdk_root()
    with sdk_lock(default_state_dir()):
        if sdk.apksigner:  # another run installed it while this one waited
            return sdk.apksigner
        if sdk.root.resolve() != root.resolve():
            # sdkmanager installs nothing without the licenses accepted in `sdk`.
            shutil.copytree(
                sdk.root / "licenses", root / "licenses", dirs_exist_ok=True
            )
        result = run(
            [sdk.sdkmanager, f"--sdk_root={root}", BUILD_TOOLS],
            check=False,
            timeout=1800,
            input_text="",
        )
    # sdkmanager exits 0 even when it refuses to install a package.
    if sdk.apksigner is None:
        reason = result.stdout.strip().splitlines()[-1:] or ["no output"]
        raise SetupError(
            f"Could not install apksigner, which verifies the Obsidian APK: {reason[0]}\n"
            f"Install it yourself: {sdk.install_command(BUILD_TOOLS)}"
        )
    return sdk.apksigner
