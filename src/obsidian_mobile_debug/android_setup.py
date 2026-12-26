"""Provision a disposable Android Obsidian runtime, including no-KVM hosts.

The Android CLI transport intentionally knows nothing about emulator lifecycle.
This module owns that boundary: official SDK installation, isolated AVD state,
software-emulator bootstrap, APK verification, and boot-health assertions.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import signal
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Generator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import children as subprocess
from .errors import OmdError
from .paths import user_path
from .timeouts import Deadline, timeout_seconds, waiting

COMMANDLINE_TOOLS_VERSION = "23.0"
COMMANDLINE_TOOLS_REVISION = "16111833"
COMMANDLINE_TOOLS_SHA1 = {
    "linux": "e025545c62a8e64c7559119566a569fb1dec5f60",
    "mac_x86_64": "112cf9618794a997ff273537d55bee02c22abffe",
    "mac_arm64": "ad03dc49bfacfd52c110b14104ea548b8a07e830",
}
OBSIDIAN_RELEASES_API = (
    "https://api.github.com/repos/obsidianmd/obsidian-releases/releases?per_page=20"
)
OBSIDIAN_SIGNER_SHA256 = (
    "bd3bd52f4427b5ab7f8059d071a35e3de943c646546d32313da5f1cac254b7e4"
)
WATCHDOG_MARKERS = (
    "WATCHDOG KILLING SYSTEM PROCESS",
    "*** GOODBYE!",
)
APP_CRASH_MARKERS = (
    "crash wasn't handled by all associated  webviews",
    "Renderer process (",
    "FATAL EXCEPTION: main",
)
SOFTWARE_WEBVIEW_FLAGS = (
    "--disable-hang-monitor",
    "--webview-verbose-logging",
)
# Preserve QEMU's broad software CPU model and boot-critical SSSE3 support.
# Masking SSSE3 makes current Android images unable to expose ADB in a practical
# time, while narrower SIMD and virtual-clock experiments did not prevent the
# modern Google WebView PNG decoder from trapping under TCG. The CDP stability
# gate therefore remains authoritative; no-KVM Linux hosts should use ReDroid.
SOFTWARE_CPU = "max"
WEBVIEW_COMMAND_LINE = "/data/local/tmp/webview-command-line"
REDROID_IMAGE_DIGEST = (
    "sha256:0a611199ba2e0b5d60af39b3327a517f6407231f4352114ed3bd3cbfe2be69aa"
)
REDROID_IMAGE = f"redroid/redroid@{REDROID_IMAGE_DIGEST}"
REDROID_BINDER_DEVICE = Path("/dev/binderfs/binder")
ALLOWED_DOWNLOAD_HOSTS = {
    "dl.google.com",
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
}


class SetupError(OmdError):
    """A setup failure with a user-actionable message."""


@dataclass(frozen=True)
class ReleaseAsset:
    name: str
    url: str
    sha256: str
    version: str


@dataclass(frozen=True)
class SetupConfig:
    api: int
    abi: str
    avd: str
    bundle: str
    gpu: str
    sdk_root: Path
    android_home: Path
    state_dir: Path
    console_port: int
    backend: str = "emulator"
    device: str = "pixel_6"
    apk: Path | None = None
    acceleration: str = "auto"
    adb_timeout: float | None = None
    boot_timeout: float | None = None
    adb_port: int = 5555
    reset: bool = False
    timeout_multiplier: int | None = None
    signer_sha256: str = OBSIDIAN_SIGNER_SHA256
    acknowledge_privileged_container: bool = False

    @property
    def serial(self) -> str:
        if self.backend == "container":
            return f"127.0.0.1:{self.adb_port}"
        return f"emulator-{self.console_port}"

    @property
    def container_name(self) -> str:
        return f"omd-{self.avd}-redroid"

    @property
    def container_data(self) -> Path:
        return (self.state_dir / "redroid" / self.avd / "data").resolve()

    @property
    def image(self) -> str:
        return f"system-images;android-{self.api};google_apis;{self.abi}"

    @property
    def env(self) -> dict[str, str]:
        env = os.environ.copy()
        env.update(
            {
                "ANDROID_SDK_ROOT": str(self.sdk_root),
                "ANDROID_HOME": str(self.sdk_root),
                "ANDROID_USER_HOME": str(self.android_home),
                "ANDROID_AVD_HOME": str(self.android_home / "avd"),
            }
        )
        return env


def default_state_dir(environ: Mapping[str, str] = os.environ) -> Path:
    if environ.get("OMD_ANDROID_STATE_DIR"):
        return user_path(environ["OMD_ANDROID_STATE_DIR"])
    cache = Path(environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
    return cache / "obsidian-mobile-debug"


def host_abi() -> str:
    machine = platform.machine().lower()
    return "arm64-v8a" if machine in {"arm64", "aarch64"} else "x86_64"


def default_sdk_root(
    environ: Mapping[str, str] = os.environ, state_dir: Path | None = None
) -> Path:
    """The SDK setup installs and the runtime commands take adb from."""
    if environ.get("ANDROID_SDK_ROOT"):
        return user_path(environ["ANDROID_SDK_ROOT"])
    homebrew = Path("/opt/homebrew/share/android-commandlinetools")
    if platform.system() == "Darwin" and homebrew.exists():
        return homebrew
    return (state_dir or default_state_dir(environ)) / "android-sdk"


def config_from_args(args: Any) -> SetupConfig:
    backend = getattr(args, "backend", "emulator")
    if backend not in {"emulator", "container"}:
        raise SetupError("--backend must be emulator or container")
    if args.api < 1:
        raise SetupError("--api must be a positive integer")
    if args.console_port < 5554 or args.console_port > 5682 or args.console_port % 2:
        raise SetupError("--console-port must be an even number from 5554 through 5682")
    adb_port = getattr(args, "adb_port", 5555)
    if adb_port < 1 or adb_port > 65535:
        raise SetupError("--adb-port must be from 1 through 65535")
    if args.timeout_multiplier is not None and args.timeout_multiplier < 1:
        raise SetupError("--timeout-multiplier must be a positive integer")
    if any(
        value is not None and value <= 0
        for value in (args.adb_timeout, args.boot_timeout)
    ):
        raise SetupError("--adb-timeout and --boot-timeout must be positive")
    signer_sha256 = args.signer_sha256.lower().replace(":", "")
    if not re.fullmatch(r"[0-9a-f]{64}", signer_sha256):
        raise SetupError(
            "--signer-sha256 must contain exactly 64 hexadecimal characters"
        )
    if not re.fullmatch(
        r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+", args.bundle
    ):
        raise SetupError(f"Invalid Android application id: {args.bundle!r}")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,42}", args.avd):
        raise SetupError("--avd must be 1-43 safe container/AVD name characters")
    acknowledge_container = getattr(args, "acknowledge_privileged_container", False)
    if backend == "container":
        if platform.system() != "Linux" or platform.machine().lower() not in {
            "x86_64",
            "amd64",
        }:
            raise SetupError(
                "The pinned ReDroid backend currently supports Linux x86_64 only"
            )
        if args.api != 34:
            raise SetupError(
                "The pinned ReDroid backend provides Android API 34; use --api 34"
            )
        if not acknowledge_container:
            raise SetupError(
                "The container backend runs a digest-pinned ReDroid image with --privileged and "
                "SELinux unavailable. Re-run with --acknowledge-privileged-container only on an "
                "isolated test host. ADB remains bound to 127.0.0.1."
            )

    state_dir = user_path(args.state_dir) if args.state_dir else default_state_dir()
    sdk_root = (
        user_path(args.sdk_root)
        if args.sdk_root
        else default_sdk_root(state_dir=state_dir)
    )
    android_home = (
        user_path(args.android_home)
        if args.android_home
        else state_dir / "android-user"
    )
    return SetupConfig(
        backend=backend,
        api=args.api,
        abi=host_abi() if args.abi == "auto" else args.abi,
        avd=args.avd,
        device=args.device,
        bundle=args.bundle,
        gpu=args.gpu,
        sdk_root=sdk_root,
        android_home=android_home,
        state_dir=state_dir,
        apk=user_path(args.apk).resolve() if args.apk else None,
        acceleration=args.acceleration,
        adb_timeout=args.adb_timeout,
        boot_timeout=args.boot_timeout,
        console_port=args.console_port,
        adb_port=adb_port,
        reset=args.reset,
        timeout_multiplier=args.timeout_multiplier,
        signer_sha256=signer_sha256,
        acknowledge_privileged_container=acknowledge_container,
    )


def cannot_run(executable: str | Path, exc: OSError) -> str:
    """Why a program did not start, and what to do about it."""
    if isinstance(exc, FileNotFoundError):
        return f"Required executable not found: {executable}"
    if isinstance(exc, PermissionError):
        fix = shlex.join(["chmod", "+x", str(executable)])
        return f"{executable} is not executable. Fix: {fix}"
    return f"Cannot run {executable}: {exc.strerror}"


def run(
    command: Sequence[str | Path],
    *,
    env: Mapping[str, str] | None = None,
    check: bool = True,
    timeout: float | None = None,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    timeout = timeout_seconds(timeout)
    rendered = [str(part) for part in command]
    try:
        with waiting(f"{Path(rendered[0]).name} to finish"):
            return subprocess.run(
                rendered,
                env=env,
                check=check,
                timeout=timeout,
                input=input_text,
                text=True,
                errors="replace",
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
    except OSError as exc:
        raise SetupError(cannot_run(rendered[0], exc)) from exc
    except subprocess.TimeoutExpired as exc:
        raise SetupError(f"Timed out after {timeout}s: {' '.join(rendered)}") from exc
    except subprocess.CalledProcessError as exc:
        output = (exc.stdout or "").strip()
        raise SetupError(
            f"Command failed ({exc.returncode}): {' '.join(rendered)}\n{output}"
        ) from exc


def _hash_file(path: Path, algorithm: str) -> str:
    digest = hashlib.new(algorithm)
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _validate_download_url(url: str) -> None:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in ALLOWED_DOWNLOAD_HOSTS:
        raise SetupError(f"Refusing untrusted Android setup download URL: {url!r}")


@waiting("a download")
def _download(url: str, destination: Path) -> None:
    _validate_download_url(url)
    destination.parent.mkdir(parents=True, exist_ok=True)
    request = urllib.request.Request(
        url, headers={"User-Agent": "obsidian-mobile-debug"}
    )
    # Per process, so concurrent runs never write into each other's download.
    temporary = destination.with_name(f"{destination.name}.{os.getpid()}.part")
    try:
        # URL and redirect destination are constrained to the HTTPS allowlist.
        with (
            urllib.request.urlopen(  # nosec B310
                request, timeout=timeout_seconds()
            ) as response,
            temporary.open("wb") as output,
        ):
            _validate_download_url(response.geturl())
            shutil.copyfileobj(response, output)
        temporary.replace(destination)
    except urllib.error.URLError as exc:
        raise SetupError(
            f"Could not download {url}: {exc}\nCheck the network, then retry."
        ) from exc
    finally:
        temporary.unlink(missing_ok=True)


def _commandline_tools_spec() -> tuple[str, str]:
    system = platform.system()
    if system == "Linux":
        archive = "linux"
    elif system == "Darwin":
        archive = (
            "mac_arm64"
            if platform.machine().lower() in {"arm64", "aarch64"}
            else "mac_x86_64"
        )
    else:
        raise SetupError(
            f"Automatic Android SDK installation is not supported on {system}"
        )
    return (
        (
            f"https://dl.google.com/android/repository/commandlinetools-{archive}-"
            f"{COMMANDLINE_TOOLS_REVISION}_latest.zip"
        ),
        COMMANDLINE_TOOLS_SHA1[archive],
    )


def _version(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in text.split("."))


def _commandline_tools_version(target: Path) -> tuple[int, ...]:
    properties = target / "source.properties"
    text = properties.read_text() if properties.is_file() else ""
    match = re.search(r"^Pkg\.Revision=([0-9.]+)\s*$", text, re.MULTILINE)
    return _version(match.group(1)) if match else ()


def ensure_commandline_tools(config: SetupConfig) -> Path:
    target = config.sdk_root / "cmdline-tools" / "latest"
    sdkmanager = target / "bin" / "sdkmanager"
    # Upgrade older tools in place, but never downgrade a newer shared SDK.
    if sdkmanager.is_file() and _commandline_tools_version(target) >= _version(
        COMMANDLINE_TOOLS_VERSION
    ):
        return sdkmanager
    if not shutil.which("java"):
        raise SetupError(
            "Java 21+ is required. Install a JRE first "
            "(Ubuntu: sudo apt-get install openjdk-21-jre-headless)."
        )

    url, expected_sha1 = _commandline_tools_spec()
    archive = config.state_dir / "downloads" / Path(url).name
    if not archive.exists() or _hash_file(archive, "sha1") != expected_sha1:
        _download(url, archive)
    actual_sha1 = _hash_file(archive, "sha1")
    if actual_sha1 != expected_sha1:
        raise SetupError(
            f"Android command-line tools checksum mismatch: expected {expected_sha1}, got {actual_sha1}"
        )

    temporary = config.state_dir / "commandline-tools-extract"
    shutil.rmtree(temporary, ignore_errors=True)
    temporary.mkdir(parents=True)
    with zipfile.ZipFile(archive) as package:
        root = temporary.resolve()
        for member in package.infolist():
            destination = (temporary / member.filename).resolve()
            if not destination.is_relative_to(root):
                raise SetupError(
                    f"Android command-line tools archive contains an unsafe path: {member.filename!r}"
                )
        package.extractall(temporary)
        for member in package.infolist():
            mode = (member.external_attr >> 16) & 0o777
            if mode:
                (temporary / member.filename).chmod(mode)
    extracted = temporary / "cmdline-tools"
    if not (extracted / "bin" / "sdkmanager").is_file():
        raise SetupError(
            "Downloaded Android command-line tools archive has an unexpected layout"
        )
    shutil.rmtree(target, ignore_errors=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(extracted), str(target))
    shutil.rmtree(temporary, ignore_errors=True)
    return sdkmanager


@contextlib.contextmanager
def sdk_lock(state_dir: Path) -> Generator[None]:
    """One SDK install at a time; others wait. sdkmanager does not guard itself."""
    import fcntl

    state_dir.mkdir(parents=True, exist_ok=True)
    with (state_dir / "sdk.lock").open("w") as lock:
        with waiting("another omd to finish installing the SDK"):
            fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def ensure_sdk(config: SetupConfig) -> dict[str, Path]:
    with sdk_lock(config.state_dir):
        return _ensure_sdk(config)


def _ensure_sdk(config: SetupConfig) -> dict[str, Path]:
    sdkmanager = ensure_commandline_tools(config)
    packages = [
        "platform-tools",
        f"platforms;android-{config.api}",
        f"build-tools;{config.api}.0.0",
    ]
    if config.backend == "emulator":
        packages.extend(["emulator", config.image])
    licenses = run(
        [sdkmanager, f"--sdk_root={config.sdk_root}", "--licenses"],
        env=config.env,
        check=False,
        input_text="y\n" * 200,
    )
    if licenses.returncode not in {0, 141}:
        raise SetupError(
            f"Android SDK license acceptance failed:\n{licenses.stdout.strip()}"
        )
    # Installing a listed package already updates it; this also covers
    # cmdline-tools itself and packages an earlier run installed.
    run(
        [sdkmanager, f"--sdk_root={config.sdk_root}", "--update"],
        env=config.env,
    )
    run(
        [sdkmanager, f"--sdk_root={config.sdk_root}", *packages],
        env=config.env,
    )
    tools = {
        "sdkmanager": sdkmanager,
        "avdmanager": sdkmanager.with_name("avdmanager"),
        "adb": config.sdk_root / "platform-tools" / "adb",
        "apksigner": config.sdk_root
        / "build-tools"
        / f"{config.api}.0.0"
        / "apksigner",
    }
    if config.backend == "emulator":
        tools["emulator"] = config.sdk_root / "emulator" / "emulator"
    missing = [str(path) for path in tools.values() if not path.is_file()]
    if missing:
        raise SetupError(f"Android SDK installation is incomplete: {missing}")
    return tools


def ensure_avd(config: SetupConfig, avdmanager: Path, emulator: Path) -> None:
    config.android_home.mkdir(parents=True, exist_ok=True)
    (config.android_home / "avd").mkdir(parents=True, exist_ok=True)
    avds = run([emulator, "-list-avds"], env=config.env).stdout.splitlines()
    if config.avd in {name.strip() for name in avds} and not config.reset:
        return
    if config.avd in {name.strip() for name in avds}:
        run(
            [avdmanager, "delete", "avd", "--name", config.avd],
            env=config.env,
        )
    create_avd(config, avdmanager)


def create_avd(config: SetupConfig, avdmanager: Path) -> None:
    run(
        [
            avdmanager,
            "create",
            "avd",
            "--force",
            "--name",
            config.avd,
            "--package",
            config.image,
            "--device",
            config.device,
        ],
        env=config.env,
        input_text="no\n",
    )


def docker_prefix() -> list[str]:
    """Return a non-interactive Docker command, preferring unprivileged access."""
    docker = shutil.which("docker")
    if not docker:
        raise SetupError("Docker is required for --backend container")
    direct = run([docker, "info"], check=False)
    if direct.returncode == 0:
        return [docker]
    sudo = shutil.which("sudo")
    if sudo:
        elevated = run([sudo, "-n", docker, "info"], check=False)
        if elevated.returncode == 0:
            return [sudo, "-n", docker]
    raise SetupError(
        "Docker is installed but inaccessible. Add this user to the docker group or configure "
        "non-interactive sudo for Docker; OMD never prompts for elevation."
    )


def _remove_container_data(config: SetupConfig) -> None:
    root = (config.state_dir / "redroid").resolve()
    target = config.container_data.resolve()
    if not target.is_relative_to(root) or target == root:
        raise SetupError(
            f"Refusing to remove container data outside OMD state: {target}"
        )
    try:
        shutil.rmtree(target, ignore_errors=False)
    except FileNotFoundError:
        pass
    except PermissionError as exc:
        raise SetupError(
            f"Cannot reset root-owned ReDroid data at {target}; remove it with sudo, then retry"
        ) from exc


def ensure_redroid(config: SetupConfig) -> tuple[list[str], bool, dict[str, Any]]:
    """Start or validate the digest-pinned, loopback-only ReDroid container."""
    if not REDROID_BINDER_DEVICE.exists():
        raise SetupError(
            "BinderFS is required for ReDroid. On Ubuntu install the matching "
            "linux-modules-extra package, load binder_linux, and mount binderfs at /dev/binderfs."
        )
    docker = docker_prefix()
    run([*docker, "pull", REDROID_IMAGE])
    image = (
        run(
            [
                *docker,
                "image",
                "inspect",
                REDROID_IMAGE,
                "--format",
                "{{.Id}} {{.Architecture}}",
            ],
        )
        .stdout.strip()
        .split()
    )
    if image != [REDROID_IMAGE_DIGEST, "amd64"]:
        raise SetupError(
            f"Pinned ReDroid image identity mismatch: expected {[REDROID_IMAGE_DIGEST, 'amd64']}, "
            f"got {image}"
        )

    redroid_root = (config.state_dir / "redroid").resolve()
    instance_root = config.container_data.parent
    redroid_root.mkdir(parents=True, mode=0o700, exist_ok=True)
    instance_root.mkdir(mode=0o700, exist_ok=True)
    redroid_root.chmod(0o700)
    instance_root.chmod(0o700)

    inspect = run(
        [
            *docker,
            "inspect",
            config.container_name,
            "--format",
            "{{.State.Running}} {{.Config.Image}}",
        ],
        check=False,
    )
    if config.reset and inspect.returncode == 0:
        run([*docker, "rm", "-f", config.container_name])
        inspect = run([*docker, "inspect", config.container_name], check=False)
    if config.reset:
        _remove_container_data(config)

    launched = False
    if inspect.returncode == 0:
        state = inspect.stdout.strip().split(maxsplit=1)
        if state != ["true", REDROID_IMAGE]:
            raise SetupError(
                f"Existing container {config.container_name!r} has unexpected state/image: {state}"
            )
    else:
        config.container_data.mkdir(parents=True, mode=0o700, exist_ok=True)
        config.container_data.chmod(0o700)
        run(
            [
                *docker,
                "run",
                "-d",
                "--rm",
                "--privileged",
                "--name",
                config.container_name,
                "--mount",
                f"type=bind,src={config.container_data},dst=/data",
                "--publish",
                f"127.0.0.1:{config.adb_port}:5555",
                REDROID_IMAGE,
                "androidboot.redroid_gpu_mode=guest",
                "androidboot.use_memfd=true",
            ],
        )
        launched = True

    identity_template = (
        "{{.State.Running}}\n{{.Config.Image}}\n{{.HostConfig.Privileged}}\n"
        '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Source}}{{end}}{{end}}'
    )
    identity = (
        run(
            [*docker, "inspect", config.container_name, "--format", identity_template],
        )
        .stdout.strip()
        .splitlines()
    )
    expected_identity = [
        "true",
        REDROID_IMAGE,
        "true",
        str(config.container_data.resolve()),
    ]
    if identity != expected_identity:
        if launched:
            run([*docker, "rm", "-f", config.container_name], check=False)
        raise SetupError(
            f"Refusing ReDroid container with unexpected runtime identity: {identity}; "
            f"expected {expected_identity}"
        )

    binding = run([*docker, "port", config.container_name, "5555/tcp"]).stdout.strip()
    expected_binding = f"127.0.0.1:{config.adb_port}"
    if binding != expected_binding:
        if launched:
            run([*docker, "rm", "-f", config.container_name], check=False)
        raise SetupError(
            f"Refusing non-loopback or unexpected ReDroid ADB binding: {binding!r}; "
            f"expected {expected_binding!r}"
        )
    return (
        docker,
        launched,
        {
            "name": config.container_name,
            "image": REDROID_IMAGE,
            "imageDigest": REDROID_IMAGE_DIGEST,
            "adbBinding": binding,
            "data": str(config.container_data),
            "privileged": True,
        },
    )


def choose_acceleration(requested: str, emulator: Path, env: Mapping[str, str]) -> str:
    if requested in {"on", "off"}:
        return requested
    check = run([emulator, "-accel-check"], env=env, check=False)
    return "on" if check.returncode == 0 else "off"


def emulator_command(
    config: SetupConfig, emulator: Path, acceleration: str
) -> list[str]:
    gpu = "software" if config.gpu == "auto" and acceleration == "off" else config.gpu
    cores = min(os.cpu_count() or 2, 4)
    command = [
        str(emulator),
        "-avd",
        config.avd,
        "-port",
        str(config.console_port),
        "-accel",
        acceleration,
        "-no-window",
        "-no-audio",
        "-no-boot-anim",
        "-gpu",
        gpu,
        "-memory",
        "4096",
        "-cores",
        str(cores),
        "-no-metrics",
        "-no-sim",
    ]
    if config.reset:
        command.append("-wipe-data")
    if acceleration == "off":
        command.extend(
            [
                "-no-snapshot",
                "-skin",
                "480x800",
                "-selinux",
                "permissive",
                "-qemu",
                "-cpu",
                SOFTWARE_CPU,
            ]
        )
    return command


def _adb(
    adb: Path,
    serial: str,
    *args: str,
    check: bool = True,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    return run([adb, "-s", serial, *args], check=check, timeout=timeout)


def _adb_text(
    adb: Path,
    serial: str,
    *args: str,
    check: bool = True,
    timeout: float | None = None,
) -> str:
    return (
        _adb(adb, serial, *args, check=check, timeout=timeout)
        .stdout.strip()
        .replace("\r", "")
    )


@waiting("the emulator to connect to adb")
def wait_for_adb(adb: Path, serial: str, timeout: float | None) -> None:
    deadline = Deadline(timeout)
    while not deadline.expired():
        state = _adb_text(
            adb, serial, "get-state", check=False, timeout=deadline.remaining()
        )
        if state == "device":
            return
        time.sleep(deadline.delay(5))
    raise SetupError(
        f"{serial} did not become available through ADB within {deadline.seconds}s"
    )


@waiting("the container to connect to adb")
def connect_container_adb(config: SetupConfig, adb: Path) -> None:
    deadline = Deadline(config.adb_timeout)
    while not deadline.expired():
        _adb(adb, config.serial, "reconnect", check=False, timeout=deadline.remaining())
        run([adb, "connect", config.serial], check=False, timeout=deadline.remaining())
        if (
            _adb_text(
                adb,
                config.serial,
                "get-state",
                check=False,
                timeout=deadline.remaining(),
            )
            == "device"
        ):
            return
        time.sleep(deadline.delay(2))
    raise SetupError(
        f"Digest-pinned ReDroid did not become available at {config.serial} within "
        f"{deadline.seconds}s"
    )


def bootstrap_software_emulator(config: SetupConfig, adb: Path) -> None:
    wait_for_adb(adb, config.serial, config.adb_timeout)
    root = _adb_text(adb, config.serial, "root", check=False)
    if "cannot run as root" in root.lower():
        raise SetupError(
            "Software bootstrap requires an Android userdebug image with adb root support"
        )
    wait_for_adb(adb, config.serial, config.adb_timeout)

    # WebView flags still require root even without a service override.
    if config.timeout_multiplier is None:
        return
    _adb(adb, config.serial, "shell", "setenforce", "0")
    _adb(
        adb,
        config.serial,
        "shell",
        "setprop",
        "ro.hw_timeout_multiplier",
        str(config.timeout_multiplier),
    )
    multiplier = _adb_text(
        adb, config.serial, "shell", "getprop", "ro.hw_timeout_multiplier"
    )
    if multiplier != str(config.timeout_multiplier):
        raise SetupError(
            f"Failed to set ro.hw_timeout_multiplier: expected {config.timeout_multiplier}, got {multiplier!r}"
        )
    _adb(adb, config.serial, "shell", "setenforce", "1")
    enforcing = _adb_text(adb, config.serial, "shell", "getenforce")
    if enforcing != "Enforcing":
        raise SetupError(
            f"Refusing to continue while SELinux is {enforcing or 'unknown'}"
        )

    # ADB is available before Android finishes activating its APEX modules. Do
    # not call `stop` here unless system_server was already running: interrupting
    # init that early can leave ART dependencies unmounted. On TCG the property
    # is normally installed minutes before system_server starts, so init can
    # continue naturally. A faster host may already have started system_server;
    # restart services there so the process observes the new multiplier.
    system_server = _adb_text(
        adb, config.serial, "shell", "pidof", "system_server", check=False
    )
    restart_services = bool(system_server)
    if restart_services:
        _adb(adb, config.serial, "shell", "stop")
    _adb(adb, config.serial, "logcat", "-c", check=False)
    if restart_services:
        _adb(adb, config.serial, "shell", "start")


def boot_state(
    config: SetupConfig,
    adb: Path,
    acceleration: str,
    *,
    deadline: Deadline | None = None,
) -> dict[str, str]:
    deadline = deadline or Deadline()
    state = {
        "adb": _adb_text(
            adb, config.serial, "get-state", check=False, timeout=deadline.remaining()
        ),
        "bootCompleted": _adb_text(
            adb,
            config.serial,
            "shell",
            "getprop",
            "sys.boot_completed",
            check=False,
            timeout=deadline.remaining(),
        ),
        "systemServer": _adb_text(
            adb,
            config.serial,
            "shell",
            "pidof",
            "system_server",
            check=False,
            timeout=deadline.remaining(),
        ),
        "packageService": _adb_text(
            adb,
            config.serial,
            "shell",
            "service",
            "check",
            "package",
            check=False,
            timeout=deadline.remaining(),
        ),
        "selinux": _adb_text(
            adb,
            config.serial,
            "shell",
            "getenforce",
            check=False,
            timeout=deadline.remaining(),
        ),
        "timeoutMultiplier": _adb_text(
            adb,
            config.serial,
            "shell",
            "getprop",
            "ro.hw_timeout_multiplier",
            check=False,
            timeout=deadline.remaining(),
        ),
    }
    state["ready"] = str(
        state["adb"] == "device"
        and state["bootCompleted"] == "1"
        and bool(state["systemServer"])
        and state["packageService"] == "Service package: found"
        and state["selinux"]
        == ("Disabled" if config.backend == "container" else "Enforcing")
        and (
            config.backend == "container"
            or acceleration != "off"
            or config.timeout_multiplier is None
            or state["timeoutMultiplier"] == str(config.timeout_multiplier)
        )
    ).lower()
    return state


def wait_for_stable_boot(
    config: SetupConfig, adb: Path, acceleration: str
) -> dict[str, str]:
    deadline = Deadline(config.boot_timeout)
    last: dict[str, str] = {}
    while not deadline.expired():
        last = boot_state(config, adb, acceleration, deadline=deadline)
        print(
            f"boot={last['bootCompleted'] or '-'} server={last['systemServer'] or '-'} "
            f"package={last['packageService'] or '-'} selinux={last['selinux'] or '-'}",
            file=sys.stderr,
            flush=True,
        )
        if last["ready"] == "true":
            first_pid = last["systemServer"]
            time.sleep(deadline.delay(30))
            if deadline.expired():
                break
            stable = boot_state(config, adb, acceleration, deadline=deadline)
            if stable["ready"] != "true" or stable["systemServer"] != first_pid:
                raise SetupError(
                    "Android reached boot_completed but did not remain stable for 30 seconds: "
                    f"before={last}, after={stable}"
                )
            logs = _adb_text(
                adb,
                config.serial,
                "logcat",
                "-d",
                "-v",
                "brief",
                check=False,
                timeout=deadline.remaining(),
            )
            marker = next((value for value in WATCHDOG_MARKERS if value in logs), None)
            if marker:
                raise SetupError(
                    f"Android watchdog failure detected after bootstrap: {marker}"
                )
            return stable
        time.sleep(deadline.delay(15))
    raise SetupError(
        f"Android did not reach a stable boot within {deadline.seconds}s: {last}"
    )


def _release_apks(release: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [
        asset
        for asset in release.get("assets", [])
        if asset.get("name", "").endswith(".apk")
    ]


def select_release_asset(releases: Sequence[Mapping[str, Any]]) -> ReleaseAsset:
    """The APK of the newest stable release; desktop-only patch releases ship none."""
    payload = next(
        (
            release
            for release in releases
            if not release.get("prerelease") and _release_apks(release)
        ),
        None,
    )
    if payload is None:
        raise SetupError(
            f"None of the {len(releases)} latest Obsidian releases ships an APK"
        )
    candidates = _release_apks(payload)
    if len(candidates) != 1:
        raise SetupError(
            f"Expected one APK in Obsidian release {payload.get('tag_name')}, found {len(candidates)}"
        )
    asset = candidates[0]
    digest = str(asset.get("digest") or "")
    if not digest.startswith("sha256:") or not re.fullmatch(
        r"[0-9a-fA-F]{64}", digest[7:]
    ):
        raise SetupError("The latest Obsidian APK has no valid GitHub SHA-256 digest")
    return ReleaseAsset(
        name=asset["name"],
        url=asset["browser_download_url"],
        sha256=digest[7:].lower(),
        version=str(payload.get("tag_name") or "unknown"),
    )


def latest_obsidian_asset() -> ReleaseAsset:
    request = urllib.request.Request(
        OBSIDIAN_RELEASES_API,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "obsidian-mobile-debug",
        },
    )
    try:
        # This request is fixed to the official GitHub HTTPS API endpoint.
        with urllib.request.urlopen(  # nosec B310
            request, timeout=timeout_seconds()
        ) as response:
            releases = json.load(response)
    except urllib.error.URLError as exc:
        raise SetupError(
            f"Could not ask GitHub for the latest Obsidian release: {exc}\n"
            "Check the network and retry, or pass a downloaded APK with --apk <file>."
        ) from exc
    return select_release_asset(releases)


def verify_apk_signature(
    apksigner: Path, apk: Path, expected_signer: str
) -> dict[str, str]:
    result = run([apksigner, "verify", "--verbose", "--print-certs", apk])
    signers = re.findall(
        r"Signer #\d+ certificate SHA-256 digest: ([0-9a-fA-F]{64})", result.stdout
    )
    if len(signers) != 1:
        raise SetupError(
            "apksigner did not report exactly one recognizable signer certificate"
        )
    signer = signers[0].lower()
    if signer != expected_signer:
        raise SetupError(
            f"Obsidian APK signer mismatch: expected {expected_signer}, got {signer}"
        )
    if "Verified using v2 scheme (APK Signature Scheme v2): true" not in result.stdout:
        raise SetupError("Obsidian APK did not verify with APK Signature Scheme v2")
    return {"signerSha256": signer, "schemeV2": "true"}


def obtain_apk(
    local: Path | None,
    state_dir: Path,
    apksigner: Path,
    signer_sha256: str = OBSIDIAN_SIGNER_SHA256,
) -> tuple[Path, dict[str, str]]:
    """A verified Obsidian APK: ``local``, or the latest release (cached)."""
    if local:
        if not local.is_file():
            raise SetupError(
                f"The Obsidian APK {local} does not exist.\n"
                "Correct --apk, or leave it out to use the latest official release."
            )
        apk = local
        version = "local"
        expected_digest = _hash_file(apk, "sha256")
    else:
        asset = latest_obsidian_asset()
        apk = state_dir / "downloads" / asset.name
        version = asset.version
        expected_digest = asset.sha256
        if not apk.exists() or _hash_file(apk, "sha256") != expected_digest:
            _download(asset.url, apk)
    actual_digest = _hash_file(apk, "sha256")
    if actual_digest != expected_digest:
        raise SetupError(
            f"Obsidian APK digest mismatch: expected {expected_digest}, got {actual_digest}"
        )
    signature = verify_apk_signature(apksigner, apk, signer_sha256)
    return apk, {
        "version": version,
        "sha256": actual_digest,
        **signature,
    }


def configure_webview_flags(
    config: SetupConfig,
    adb: Path,
    flags: Sequence[str] = SOFTWARE_WEBVIEW_FLAGS,
) -> list[str]:
    """Install verified userdebug-only WebView flags.

    The software emulator disables Chromium's hang monitor because TCG can look
    dead while making progress. The native container enables verbose logging
    only. CDP and process-stability checks remain authoritative in both cases.
    """
    build_type = _adb_text(adb, config.serial, "shell", "getprop", "ro.build.type")
    if build_type not in {"userdebug", "eng"}:
        raise SetupError(
            "WebView command-line configuration requires an Android userdebug or eng image; "
            f"refusing to modify a {build_type or 'unknown'} build"
        )

    contents = f"_ {' '.join(flags)}\n"
    with tempfile.TemporaryDirectory(prefix="omd-webview-") as temporary:
        source = Path(temporary) / "webview-command-line"
        source.write_text(contents)
        _adb(
            adb,
            config.serial,
            "push",
            str(source),
            f"{WEBVIEW_COMMAND_LINE}.new",
        )
    _adb(
        adb,
        config.serial,
        "shell",
        "mv",
        f"{WEBVIEW_COMMAND_LINE}.new",
        WEBVIEW_COMMAND_LINE,
    )
    _adb(
        adb,
        config.serial,
        "shell",
        "chown",
        "root:root",
        WEBVIEW_COMMAND_LINE,
    )
    _adb(
        adb,
        config.serial,
        "shell",
        "chmod",
        "0644",
        WEBVIEW_COMMAND_LINE,
    )
    installed = _adb_text(adb, config.serial, "shell", "cat", WEBVIEW_COMMAND_LINE)
    if installed != contents.strip():
        raise SetupError(
            "Failed to verify the isolated AVD's WebView command-line file: "
            f"expected {contents.strip()!r}, got {installed!r}"
        )
    return list(flags)


def own_scope_prefix(config: SetupConfig) -> list[str]:
    """Run the emulator in its own systemd user scope when one is available.

    A new session alone does not let the emulator outlive its caller: it stays
    in the caller's cgroup, and stopping that cgroup (closing a terminal tab,
    restarting an agent) kills every process in it. ``systemd-run --scope``
    execs in place, so the emulator keeps this process as its parent and its
    PID; only the cgroup changes.
    """
    systemd_run = shutil.which("systemd-run")
    if platform.system() != "Linux" or not systemd_run:
        return []
    try:
        probe = run(
            [systemd_run, "--user", "--scope", "--quiet", "--collect", "true"],
            check=False,
            timeout=10,
        )
    except SetupError:
        return []
    if probe.returncode != 0:
        return []
    unit = f"omd-emulator-{config.avd}-{config.console_port}"
    return [
        systemd_run,
        "--user",
        "--scope",
        "--quiet",
        "--collect",
        f"--unit={unit}",
        "--",
    ]


def launch_emulator(config: SetupConfig, command: Sequence[str]) -> tuple[int, Path]:
    config.state_dir.mkdir(parents=True, exist_ok=True)
    log_path = config.state_dir / f"{config.avd}-emulator.log"
    log = log_path.open("ab", buffering=0)
    try:
        process = subprocess.Popen(
            [*own_scope_prefix(config), *command],
            env=config.env,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    finally:
        log.close()
    (config.state_dir / f"{config.avd}.pid").write_text(f"{process.pid}\n")
    time.sleep(2)
    if process.poll() is not None:
        tail = log_path.read_text(errors="replace").splitlines()[-40:]
        tail_text = "\n".join(tail)
        raise SetupError(f"Android emulator exited during startup:\n{tail_text}")
    return process.pid, log_path


def terminate_launched_emulator(
    pid: int,
    adb: Path | None = None,
    serial: str | None = None,
) -> None:
    """Shut down the launched emulator cleanly, then use scoped fallbacks."""
    if adb is not None and serial is not None:
        with contextlib.suppress(SetupError):
            _adb(adb, serial, "shell", "sync", check=False, timeout=120)
            _adb(adb, serial, "shell", "reboot", "-p", check=False, timeout=30)
        graceful_deadline = time.monotonic() + 60
        while time.monotonic() < graceful_deadline:
            try:
                waited, _status = os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                return
            if waited == pid:
                return
            time.sleep(0.25)
        with contextlib.suppress(SetupError):
            _adb(adb, serial, "emu", "kill", check=False, timeout=30)
        console_deadline = time.monotonic() + 30
        while time.monotonic() < console_deadline:
            try:
                waited, _status = os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                return
            if waited == pid:
                return
            time.sleep(0.25)

    try:
        os.killpg(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        try:
            waited, _status = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            return
        if waited == pid:
            return
        time.sleep(0.25)
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        return
    with contextlib.suppress(ChildProcessError):
        os.waitpid(pid, 0)


def _running_avd(adb: Path, serial: str) -> str | None:
    state = _adb_text(adb, serial, "get-state", check=False)
    if state not in {"device", "offline"}:
        return None
    name = _adb_text(adb, serial, "emu", "avd", "name", check=False)
    return name.splitlines()[0].strip() if name else None


@waiting("Obsidian to install and open")
def install_and_launch(
    config: SetupConfig,
    adb: Path,
    apk: Path,
) -> tuple[int, str]:
    from .android import unix_socket_names

    _adb(adb, config.serial, "install", "-r", str(apk))
    _adb(adb, config.serial, "logcat", "-c", check=False)
    _adb(
        adb,
        config.serial,
        "shell",
        "am",
        "start",
        "-n",
        f"{config.bundle}/.MainActivity",
    )
    deadline = Deadline()
    while not deadline.expired():
        pid_text = _adb_text(
            adb,
            config.serial,
            "shell",
            "pidof",
            config.bundle,
            check=False,
            timeout=deadline.remaining(),
        )
        if pid_text:
            pid = int(pid_text.split()[0])
            sockets = _adb_text(
                adb,
                config.serial,
                "shell",
                "cat",
                "/proc/net/unix",
                check=False,
                timeout=deadline.remaining(),
            )
            socket = f"webview_devtools_remote_{pid}"
            if socket in unix_socket_names(sockets):
                return pid, socket
        time.sleep(deadline.delay(5))
    raise SetupError(
        f"Obsidian launched but did not expose a WebView DevTools socket within {deadline.seconds}s"
    )


def sandboxed_renderer_pid(services: str, bundle: str, app_uid: int) -> int | None:
    """PID of the isolated WebView renderer process the app has bound, if any.

    Reads ``dumpsys activity services``: the app's SandboxedProcessService
    record names its hosting process, and the ``/u<user>a<appId>i<n>`` suffix
    marks an isolated UID started for exactly this app. This holds on every
    Android release, unlike the "Multiprocess enabled" line ``dumpsys
    webviewupdate`` dropped in Android 15.
    """
    user, app_id = divmod(app_uid, 100_000)
    header = f" u{user} {bundle}/org.chromium.content.app.SandboxedProcessService"
    renderer = re.compile(
        rf"^\s*app=ProcessRecord\{{\S+ (\d+):\S*/u{user}a{app_id - 10_000}i\d+\}}",
        re.MULTILINE,
    )
    # Every record starts with a "* ServiceRecord{" or "* Destroy ServiceRecord{" line.
    for record in re.split(
        r"^\s*\*[^\n{]*ServiceRecord\{", services, flags=re.MULTILINE
    )[1:]:
        if header in record.split("\n", 1)[0] and (match := renderer.search(record)):
            return int(match.group(1))
    return None


@waiting("Obsidian to start its page process")
def wait_for_sandboxed_renderer(
    config: SetupConfig,
    adb: Path,
    app_uid: int,
    timeout: float | None = None,
) -> int:
    deadline = Deadline(timeout)
    while True:
        services = _adb_text(
            adb,
            config.serial,
            "shell",
            "dumpsys",
            "activity",
            "services",
            "SandboxedProcessService",
            check=False,
            timeout=deadline.remaining(),
        )
        pid = sandboxed_renderer_pid(services, config.bundle, app_uid)
        if pid is not None:
            return pid
        if deadline.expired():
            raise SetupError(
                f"{config.bundle} did not bind an isolated WebView renderer process within {deadline.seconds}s"
            )
        time.sleep(deadline.delay(5))


def verify_android_sandbox(
    config: SetupConfig,
    adb: Path,
    app_pid: int,
) -> dict[str, Any]:
    """Prove the installed app runs under its package UID with multiprocess WebView."""
    package = _adb_text(
        adb, config.serial, "shell", "dumpsys", "package", config.bundle
    )
    package_uid_match = re.search(r"\b(?:userId|appId)=(\d+)\b", package)
    if not package_uid_match:
        raise SetupError(f"Could not determine Android package UID for {config.bundle}")
    package_uid = int(package_uid_match.group(1))
    status = _adb_text(adb, config.serial, "shell", "cat", f"/proc/{app_pid}/status")
    process_uid_match = re.search(r"^Uid:\s+(\d+)", status, re.MULTILINE)
    if not process_uid_match:
        raise SetupError(
            f"Could not determine Linux UID for Obsidian process {app_pid}"
        )
    process_uid = int(process_uid_match.group(1))
    if package_uid < 10_000 or process_uid != package_uid:
        raise SetupError(
            "Obsidian did not run under its isolated Android application UID: "
            f"package={package_uid}, process={process_uid}"
        )
    renderer_pid = wait_for_sandboxed_renderer(config, adb, package_uid)
    webview = _adb_text(adb, config.serial, "shell", "dumpsys", "webviewupdate")
    webview_package = re.search(
        r"Current WebView package \(name, version\): \(([^,]+), ([^)]+)\)", webview
    )
    if not webview_package:
        raise SetupError("Could not identify the active Android WebView package")
    app_version = re.search(r"\bversionName=(\S+)", package)
    return {
        "appVersion": app_version.group(1) if app_version else None,
        "packageUid": package_uid,
        "processUid": process_uid,
        "webviewMultiprocess": True,
        "webviewRendererPid": renderer_pid,
        "webviewPackage": webview_package.group(1),
        "webviewVersion": webview_package.group(2),
    }


@waiting("Obsidian to stay up without a restart")
def verify_cdp_runtime(
    config: SetupConfig,
    adb: Path,
    app_pid: int,
    socket: str,
) -> dict[str, Any]:
    """Require two evaluations against one stable, crash-free CDP target.

    Obsidian replaces its initial WebView during first-run startup. On a TCG
    host that transition can take minutes and close an otherwise healthy CDP
    connection. Retry target-lifecycle disconnects, but only while the same app
    process remains alive and logcat has no renderer/app crash marker.
    """
    from .android import discover_page_ws, ev

    # Give the WebView a quiet startup window before DevTools attaches. This is
    # cheap under acceleration and prevents CDP from competing with first-load
    # renderer initialization under TCG.
    time.sleep(30)
    forwarded = _adb_text(
        adb, config.serial, "forward", "tcp:0", f"localabstract:{socket}"
    )
    try:
        port = int(forwarded.splitlines()[-1])
    except (ValueError, IndexError) as exc:
        raise SetupError(
            f"ADB did not allocate a CDP forwarding port: {forwarded!r}"
        ) from exc

    results: list[Any] = []
    target_url = ""
    transitions = 0
    deadline = Deadline()
    try:
        while not deadline.expired():
            try:
                target, target_url = discover_page_ws(port, deadline.remaining())
                first = asyncio.run(ev(port, "1+1", eval_timeout=deadline.remaining()))
                target_after_first, _url = discover_page_ws(port, deadline.remaining())
            except Exception:  # noqa: BLE001
                _assert_cdp_health(config, adb, app_pid)
                transitions += 1
                time.sleep(deadline.delay(10))
                continue
            if first != 2:
                raise SetupError(
                    f"Obsidian CDP returned an unexpected smoke result: {first!r}"
                )
            if target_after_first != target:
                _assert_cdp_health(config, adb, app_pid)
                transitions += 1
                time.sleep(deadline.delay(10))
                continue

            time.sleep(deadline.delay(30))
            if deadline.expired():
                break
            try:
                target_before_second, _url = discover_page_ws(
                    port, deadline.remaining()
                )
                if target_before_second != target:
                    _assert_cdp_health(config, adb, app_pid)
                    transitions += 1
                    continue
                second = asyncio.run(ev(port, "1+1", eval_timeout=deadline.remaining()))
                target_after_second, _url = discover_page_ws(port, deadline.remaining())
            except Exception:  # noqa: BLE001
                _assert_cdp_health(config, adb, app_pid)
                transitions += 1
                time.sleep(deadline.delay(10))
                continue
            if second != 2:
                raise SetupError(
                    f"Obsidian CDP returned an unexpected smoke result: {second!r}"
                )
            if target_after_second != target:
                _assert_cdp_health(config, adb, app_pid)
                transitions += 1
                time.sleep(deadline.delay(10))
                continue
            results = [first, second]
            break
        if not results:
            raise SetupError(
                f"Obsidian did not expose one stable CDP page for 30 seconds within {deadline.seconds}s "
                f"({transitions} target transitions)"
            )
    finally:
        _adb(
            adb,
            config.serial,
            "forward",
            "--remove",
            f"tcp:{port}",
            check=False,
        )

    _assert_cdp_health(config, adb, app_pid)
    return {
        "evaluations": results,
        "warmupSeconds": 30,
        "stabilitySeconds": 30,
        "targetUrl": target_url,
        "startupTargetTransitions": transitions,
    }


def _assert_cdp_health(config: SetupConfig, adb: Path, app_pid: int) -> None:
    """Reject CDP retries if the app died or logcat reports a real crash."""
    app_pids = _adb_text(
        adb, config.serial, "shell", "pidof", config.bundle, check=False
    ).split()
    if str(app_pid) not in app_pids:
        raise SetupError(
            f"Obsidian process {app_pid} did not survive the CDP stability check: {app_pids}"
        )
    logs = _adb_text(adb, config.serial, "logcat", "-d", "-v", "brief", check=False)
    marker = next((value for value in APP_CRASH_MARKERS if value in logs), None)
    if marker:
        raise SetupError(
            f"Obsidian/WebView crash detected during CDP stability check: {marker}"
        )


def capture_failure_diagnostics(adb: Path, serial: str, path: Path) -> Path | None:
    """Persist isolated-runtime logcat before failure cleanup removes access."""
    try:
        result = _adb(
            adb,
            serial,
            "logcat",
            "-d",
            "-v",
            "threadtime",
            check=False,
            timeout=120,
        )
        if not result.stdout.strip():
            return None
        path.write_text(result.stdout)
        path.chmod(0o600)
        return path
    except (SetupError, OSError):
        return None


def setup(config: SetupConfig) -> dict[str, Any]:
    tools = ensure_sdk(config)
    pid: int | None = None
    docker: list[str] | None = None
    container_launched = False
    container_report: dict[str, Any] | None = None
    try:
        if config.backend == "container":
            acceleration = "native-container"
            log_path: Path | None = None
            docker, container_launched, container_report = ensure_redroid(config)
            connect_container_adb(config, tools["adb"])
            root = _adb_text(tools["adb"], config.serial, "root", check=False)
            if "cannot run as root" in root.lower():
                raise SetupError(
                    "The pinned ReDroid image did not allow its expected adb root"
                )
            wait_for_adb(tools["adb"], config.serial, config.adb_timeout)
        else:
            ensure_avd(config, tools["avdmanager"], tools["emulator"])
            acceleration = choose_acceleration(
                config.acceleration, tools["emulator"], config.env
            )
            existing = _running_avd(tools["adb"], config.serial)
            if existing and existing != config.avd:
                raise SetupError(
                    f"{config.serial} already belongs to AVD {existing!r}; "
                    "stop it or choose another --console-port"
                )
            log_path = config.state_dir / f"{config.avd}-emulator.log"
            if not existing:
                command = emulator_command(config, tools["emulator"], acceleration)
                pid, log_path = launch_emulator(config, command)

            if acceleration == "off":
                bootstrap_software_emulator(config, tools["adb"])
            else:
                wait_for_adb(tools["adb"], config.serial, config.adb_timeout)
        stable = wait_for_stable_boot(config, tools["adb"], acceleration)

        webview_flags: list[str] = []
        if config.backend == "container":
            webview_flags = configure_webview_flags(
                config, tools["adb"], ("--webview-verbose-logging",)
            )
        elif acceleration == "off":
            webview_flags = configure_webview_flags(config, tools["adb"])

        apk, apk_report = obtain_apk(
            config.apk, config.state_dir, tools["apksigner"], config.signer_sha256
        )
        app_pid, socket = install_and_launch(config, tools["adb"], apk)
        sandbox_report = verify_android_sandbox(config, tools["adb"], app_pid)
        cdp_report = verify_cdp_runtime(config, tools["adb"], app_pid, socket)
        final_state = boot_state(config, tools["adb"], acceleration)
        if final_state["ready"] != "true":
            raise SetupError(
                f"Android became unhealthy after installing Obsidian: {final_state}"
            )
        if final_state["systemServer"] != stable["systemServer"]:
            raise SetupError(
                "Android system_server restarted while installing Obsidian: "
                f"before={stable['systemServer']}, after={final_state['systemServer']}"
            )
        logs = _adb_text(
            tools["adb"],
            config.serial,
            "logcat",
            "-d",
            "-v",
            "brief",
            check=False,
        )
        marker = next((value for value in WATCHDOG_MARKERS if value in logs), None)
        if marker:
            raise SetupError(
                f"Android watchdog failure detected after installing Obsidian: {marker}"
            )

        return {
            "ok": True,
            "backend": config.backend,
            "platform": platform.system(),
            "sdkRoot": str(config.sdk_root),
            "androidHome": str(config.android_home),
            "avd": config.avd,
            "serial": config.serial,
            "emulatorPid": pid,
            "emulatorLog": str(log_path) if log_path else None,
            "container": container_report,
            "api": config.api,
            "abi": config.abi,
            "acceleration": acceleration,
            "emulatorCores": (
                min(os.cpu_count() or 2, 4) if config.backend == "emulator" else None
            ),
            "softwareCpu": (
                SOFTWARE_CPU
                if config.backend == "emulator" and acceleration == "off"
                else None
            ),
            "webviewFlags": webview_flags,
            "boot": final_state,
            "security": {
                "selinux": final_state["selinux"],
                "adbBinding": (
                    container_report["adbBinding"]
                    if container_report
                    else config.serial
                ),
                "testOnlyPrivilegedContainer": config.backend == "container",
                "androidSandbox": sandbox_report,
            },
            "apk": {"path": str(apk), **apk_report},
            "obsidian": {
                "pid": app_pid,
                "devtoolsSocket": socket,
                "cdp": cdp_report,
            },
        }
    except BaseException:
        diagnostics = capture_failure_diagnostics(
            tools["adb"],
            config.serial,
            config.state_dir / f"{config.avd}-failure-logcat.txt",
        )
        if diagnostics:
            print(f"failure logcat: {diagnostics}", file=sys.stderr, flush=True)
        if pid is not None:
            terminate_launched_emulator(pid, tools["adb"], config.serial)
        if container_launched and docker is not None:
            run([*docker, "rm", "-f", config.container_name], check=False, timeout=60)
        raise


def setup_from_args(args: Any) -> int:
    try:
        config = config_from_args(args)
        if args.sdk_only:
            ensure_sdk(config)
            report = {"ok": True, "sdkRoot": str(config.sdk_root)}
        else:
            report = setup(config)
    except KeyboardInterrupt:
        print(
            "Android setup interrupted; launched runtime cleanup completed",
            file=sys.stderr,
        )
        return 130
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0
